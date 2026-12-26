"""Runtime configuration.

Configuration is loaded from the file passed with ``-c`` (chopin keeps one per
target under ``config/targets/``), else from ``<workspace>/.themis-ai.yaml`` if
present, and merged over the defaults below. Every field has a safe default so
the runtime can operate on a repository that has not been prepared for it.

Runtime state and agent artifacts live OUTSIDE the target repository, in the
state directory (see :func:`resolve_state_dir`), so a target such as Themis
never carries orchestrator files.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILENAME = ".themis-ai.yaml"
STATE_HOME_ENV = "CHOPIN_HOME"


@dataclass
class OpenAIConfig:
    """Architecture / review side."""

    model: str = "gpt-5.5"
    # Name of the environment variable holding the API key. The key itself is
    # never written to config or state.
    api_key_env: str = "OPENAI_API_KEY"
    # Character budget for repository context sent to the architect.
    context_budget_chars: int = 120_000
    # Ceiling for everything chopin sends in one request (context, documents,
    # diff). gpt-5 takes ~272k input tokens; even at 3 characters a token (code
    # and paths; prose is nearer 4), 700k characters is ~233k tokens. Each
    # repository's context_budget_chars is cut to fit what is left.
    input_budget_chars: int = 700_000
    # How much context a design review gets beside its documents: the complete
    # file tree, CLAUDE.md and the files the documents cite. Small on purpose:
    # a reviewer with the document in front of it finds more than one that
    # has to find the document in 700k characters.
    design_review_context_chars: int = 250_000
    # Reasoning effort for code reviews ("" = the API's default).
    reasoning_effort: str = "high"
    # Design work (the architect's specification and every design review) is
    # where depth pays: the strongest model at the highest effort. These calls
    # run in the background and are polled, so a long think is not cut off.
    design_model: str = "gpt-5.5-pro"
    design_reasoning_effort: str = "xhigh"
    design_timeout_seconds: int = 3600
    poll_seconds: float = 10.0
    # Character budget for diffs sent to reviewers.
    diff_budget_chars: int = 150_000
    timeout_seconds: int = 600


@dataclass
class ClaudeConfig:
    """Implementation side (Claude Code, headless)."""

    binary: str = "claude"
    # Code: the latest Opus. Design documents (chopin design): Fable, which
    # discusses the design with the OpenAI design reviewer round by round.
    model: str | None = "claude-opus-5-5"
    design_model: str | None = "claude-fable-5-2"
    permission_mode: str = "acceptEdits"
    # Claude edits the tree; the orchestrator owns every git write. Claude is
    # therefore allowed to read/edit/run builds and tests, but not touch git
    # history or the network.
    allowed_tools: list[str] = field(
        default_factory=lambda: [
            "Read", "Edit", "Write", "Glob", "Grep",
            "Bash(go build:*)", "Bash(go test:*)", "Bash(go vet:*)", "Bash(gofmt:*)",
            "Bash(make test:*)", "Bash(make lint:*)", "Bash(make build:*)",
            "Bash(make check:*)", "Bash(make vet-tags:*)", "Bash(make test-integration:*)",
            "Bash(make clean-arch:*)", "Bash(make arch-test:*)", "Bash(make coverage:*)",
            "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)",
            "Bash(ls:*)", "Bash(cat:*)",
        ]
    )
    disallowed_tools: list[str] = field(
        default_factory=lambda: [
            "Bash(git push:*)", "Bash(git merge:*)", "Bash(git rebase:*)",
            "Bash(git reset:*)", "Bash(git commit:*)", "Bash(git checkout:*)",
            "Bash(git branch:*)", "Bash(rm -rf:*)", "Bash(curl:*)", "Bash(wget:*)",
            "WebFetch", "WebSearch",
        ]
    )
    # Resume the same Claude session across fix iterations so it keeps context.
    resume_session: bool = True
    # Optional MCP config handed to Claude Code (e.g. one that starts themis-ai-mcp).
    mcp_config: str | None = None
    timeout_seconds: int = 3600


@dataclass
class CheckConfig:
    """A deterministic check run by the orchestrator (not by an agent)."""

    command: list[str] = field(default_factory=list)
    timeout_seconds: int = 900
    # Tail of output passed back to Claude on failure.
    output_tail_chars: int = 20_000


@dataclass
class WorkflowConfig:
    base_branch: str = "main"
    branch_prefix: str = "agent/"
    # Total fix cycles (test failures + review rejections) before escalating.
    max_iterations: int = 3
    # Escalate to a human once the task's combined agent spend exceeds this.
    max_cost_usd: float = 25.0
    # Pause after the architecture spec for a human approve/reject.
    require_design_approval: bool = False
    # Also pause when the architect reports open questions (e.g. it could not
    # find a referenced module in the repository).
    pause_on_open_questions: bool = True
    # Enable/disable individual review gates.
    security_review: bool = True
    final_review: bool = True
    # Reviewer findings at or above this severity block, whatever the verdict.
    block_on_severity: str = "high"
    # The same for design reviews: medium findings (an unstated atomicity rule,
    # sections that contradict each other) go back to the author too.
    design_block_on_severity: str = "medium"
    # What happens after all gates pass:
    #   commit - commit on the feature branch (no approval needed)
    #   merge  - also merge into base_branch (approval required)
    #   push   - also push the feature branch to the remote (approval required)
    delivery: str = "commit"
    remote: str = "origin"
    # Where task state, the audit log and agent artifacts are kept. Must be
    # outside the workspace. Empty: $CHOPIN_HOME/<workspace name>, else
    # ~/.chopin/<workspace name>.
    state_dir: str = ""
    # After delivery: "none" completes the task; "vm" waits for the owner to
    # try the feature on the enterprise VM (chopin verify / chopin reopen).
    verification: str = "none"
    # After an approved push, open a pull request per pushed branch with the
    # GitHub CLI (covered by the same push approval). When the CLI is missing
    # or fails, the task records a GitHub compare link instead.
    pull_request: bool = False
    pr_tool: str = "gh"
    # What a design task (chopin design) may change: its documents. A change
    # outside these globs goes back to Claude without a review.
    design_paths: list[str] = field(default_factory=lambda: ["**/*.md"])
    # Repository files given to the architect as context (globs, in order).
    context_globs: list[str] = field(
        default_factory=lambda: [
            "README.md", "CLAUDE.md", "AGENTS.md",
            "docs/**/*.md", "openspec/**/*.md",
        ]
    )


@dataclass
class GuardrailConfig:
    allow: list[str] = field(
        default_factory=lambda: [
            "read_file", "list_files", "search_code", "write_file",
            "run_tests", "run_lint", "git_status", "git_diff", "git_log",
            "git_branch", "git_commit", "write_docs", "themis_read",
        ]
    )
    require_approval: list[str] = field(
        default_factory=lambda: [
            "git_push", "git_merge", "open_pr", "delete_branch", "delete_data",
            "deploy", "modify_credentials", "modify_infrastructure",
            "approve_design",
        ]
    )
    deny: list[str] = field(
        default_factory=lambda: ["git_force_push", "git_reset_hard", "git_rewrite_history"]
    )
    # Writes to these paths are denied regardless of the action policy.
    protected_paths: list[str] = field(
        default_factory=lambda: [
            ".git", ".git/**", "agent-state/**", ".themis-ai.yaml",
            "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/id_rsa*",
            "**/secrets/**", "**/credentials*",
        ]
    )


@dataclass
class ThemisConfig:
    """Read-only access to a running Themis (greenfield) stack for the MCP domain tools.

    One base URL per bounded-context service; defaults are the local ports.
    """

    services: dict[str, str] = field(
        default_factory=lambda: {
            "evidence": "http://localhost:8081/api/v1",
            "registry": "http://localhost:8082/api/v1",
            "governance": "http://localhost:8083/api/v1",
            "communication": "http://localhost:8084/api/v1",
            "knowledge": "http://localhost:8085/api/v1",
            "intelligence": "http://localhost:8086/api/v1",
        }
    )
    # Environment variable holding a Themis API key, sent as X-API-Key.
    # Unset means no key is sent (nodes running with auth disabled).
    api_key_env: str = "THEMIS_API_KEY"
    timeout_seconds: int = 30


@dataclass
class TargetConfig:
    """Which repository this config drives, and its architecture rules."""

    name: str = ""
    # Markdown with the target's authoritative architecture rules, appended to
    # every OpenAI role. Relative paths resolve against the config file.
    notes_file: str = ""
    # Go module directory inside the repository ("." or e.g. "src/harness").
    # When a feature spans several repositories that set it, their modules are
    # linked through a go.work kept in the state directory (GOWORK), so each
    # repository builds against the others' working trees.
    go_module_dir: str = ""
    # Build/run steps shown in the enterprise-VM checklist. Placeholders:
    # {branch} {base} {sha} {repo}.
    vm_steps: list[str] = field(default_factory=list)
    # Environment for the target's checks and for Claude Code while it works on
    # this repository (e.g. keep live-model tests off the deterministic gate).
    env: dict[str, str] = field(default_factory=dict)

    def notes(self) -> str:
        return Path(self.notes_file).read_text() if self.notes_file else ""


@dataclass
class RuntimeConfig:
    target: TargetConfig = field(default_factory=TargetConfig)
    openai: OpenAIConfig = field(default_factory=OpenAIConfig)
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    tests: CheckConfig = field(default_factory=lambda: CheckConfig(command=["make", "test"]))
    lint: CheckConfig = field(default_factory=CheckConfig)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)
    guardrails: GuardrailConfig = field(default_factory=GuardrailConfig)
    themis: ThemisConfig = field(default_factory=ThemisConfig)

    @classmethod
    def load(cls, workspace: Path, path: Path | None = None) -> "RuntimeConfig":
        if path is not None and not path.exists():
            # An explicit config that is missing must not silently fall back to defaults.
            raise FileNotFoundError(f"config file not found: {path}")
        cfg_path = path or (workspace / CONFIG_FILENAME)
        data: dict[str, Any] = {}
        if cfg_path.exists():
            data = yaml.safe_load(cfg_path.read_text()) or {}
        cfg = _merge(cls(), data)
        if cfg.target.notes_file:
            notes = Path(cfg.target.notes_file).expanduser()
            if not notes.is_absolute():
                notes = cfg_path.parent / notes
            if not notes.exists():
                raise FileNotFoundError(f"target.notes_file not found: {notes}")
            cfg.target.notes_file = str(notes.resolve())
        if model := os.environ.get("THEMIS_AI_OPENAI_MODEL"):
            cfg.openai.model = model
        return cfg


def _merge(obj: Any, data: dict[str, Any]) -> Any:
    """Recursively apply a plain dict onto a dataclass instance."""
    known = {f.name for f in fields(obj)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"unknown config key: {type(obj).__name__}.{key}")
        current = getattr(obj, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ValueError(f"config key {key} must be a mapping")
            _merge(current, value)
        elif isinstance(current, dict):
            if not isinstance(value, dict):
                raise ValueError(f"config key {key} must be a mapping")
            current.update(value)
        else:
            setattr(obj, key, value)
    return obj


def resolve_state_dir(cfg: RuntimeConfig, workspace: Path) -> Path:
    """State directory for a workspace: config, then $CHOPIN_HOME, then ~/.chopin."""
    if cfg.workflow.state_dir:
        return Path(cfg.workflow.state_dir).expanduser().resolve()
    home = os.environ.get(STATE_HOME_ENV)
    base = Path(home).expanduser() if home else Path.home() / ".chopin"
    return (base / workspace.resolve().name).resolve()


@dataclass
class Repo:
    """One repository of a feature workspace."""

    name: str
    root: Path
    cfg: RuntimeConfig


def load_project(path: Path, primary: str | None = None) -> list[Repo]:
    """Load a feature workspace: several repositories developed together.

    The first repository is the primary one; its config drives the workflow
    (models, budgets, delivery, verification) and ``overrides`` in the project
    file are merged over it. Task state lives in <state home>/<project name>.
    """
    data = yaml.safe_load(path.read_text()) or {}
    unknown = set(data) - {"name", "repos", "overrides"}
    if unknown:
        raise ValueError(f"unknown project key(s): {', '.join(sorted(unknown))}")
    name = data.get("name") or path.stem
    entries = data.get("repos") or []
    if not entries:
        raise ValueError(f"project {name}: no repos")
    repos: list[Repo] = []
    for entry in entries:
        root = Path(os.path.expandvars(str(entry["path"]))).expanduser()
        # A relative path is relative to the project file, so a project can name
        # checkouts that sit beside chopin's own, wherever they are cloned.
        root = (root if root.is_absolute() else path.parent / root).resolve()
        cfg_path = Path(entry["config"])
        cfg_path = cfg_path if cfg_path.is_absolute() else path.parent / cfg_path
        cfg = RuntimeConfig.load(root, cfg_path)
        repos.append(Repo(entry.get("name") or cfg.target.name or root.name, root, cfg))
    if len({r.name for r in repos}) != len(repos):
        raise ValueError(f"project {name}: repository names must be unique")
    if primary:
        # A feature can lead in another repository of the project (e.g. a
        # Themis-only milestone): it becomes primary and takes the overrides.
        chosen = [r for r in repos if r.name == primary]
        if not chosen:
            raise ValueError(f"project {name}: no repository named {primary!r}")
        repos = chosen + [r for r in repos if r.name != primary]
    primary = repos[0].cfg
    _merge(primary, data.get("overrides") or {})
    if not primary.workflow.state_dir:
        home = os.environ.get(STATE_HOME_ENV)
        base = Path(home).expanduser() if home else Path.home() / ".chopin"
        primary.workflow.state_dir = str(base / name)
    return repos
