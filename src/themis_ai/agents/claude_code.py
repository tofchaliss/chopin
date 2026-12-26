"""Claude Code implementation agent, driven headless via ``claude -p``.

Claude edits the working tree with a restricted tool allow-list. It cannot
write git history, push, or reach the network; the orchestrator commits its
changes and hands them to the independent reviewers.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Callable

from ..config import ClaudeConfig
from . import prompts
from .base import ImplementationResult, Spec, Usage

Runner = Callable[[list[str], Path, int, dict[str, str]], subprocess.CompletedProcess]
Progress = Callable[[str], None]


# Set by an interactive Claude Code session; a nested ``claude -p`` started from
# inside one (chopin run from a Claude Code terminal) refuses to start while it is set.
NESTED_SESSION_ENV = "CLAUDECODE"


def _default_runner(cmd: list[str], cwd: Path, timeout: int,
                    extra_env: dict[str, str] | None = None,
                    on_line: Callable[[str], None] | None = None) -> subprocess.CompletedProcess:
    """Run Claude Code, handing each line of its output to ``on_line`` as it
    arrives (stream-json: one event per line), and stop it at ``timeout``."""
    env = {k: v for k, v in os.environ.items() if k != NESTED_SESSION_ENV}
    env.update(extra_env or {})
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env)
    expired = threading.Event()

    def stop() -> None:
        expired.set()
        proc.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    err: list[str] = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    reader.start()
    out: list[str] = []
    try:
        for line in proc.stdout:
            out.append(line)
            if on_line:
                on_line(line)
        proc.wait()
    finally:
        timer.cancel()
        reader.join()
    if expired.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout, output="".join(out))
    return subprocess.CompletedProcess(cmd, proc.returncode, "".join(out), "".join(err))


def describe(line: str) -> list[str]:
    """What one stream-json event says Claude is doing, as short lines
    (a tool call with its main argument, or the first line of its text)."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return []
    if not isinstance(event, dict) or event.get("type") != "assistant":
        return []
    out = []
    for item in (event.get("message") or {}).get("content") or []:
        if item.get("type") == "tool_use":
            args = item.get("input") or {}
            arg = next((str(args[k]) for k in ("file_path", "path", "pattern", "command", "url")
                        if args.get(k)), "")
            out.append(_short(f"{item.get('name', 'tool')} {arg}".strip()))
        elif item.get("type") == "text" and (item.get("text") or "").strip():
            out.append(_short("says: " + item["text"].strip().splitlines()[0]))
    return out


def _short(text: str, limit: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


class ClaudeCodeImplementer:
    def __init__(self, cfg: ClaudeConfig, workspace: Path, runner: Runner | None = None,
                 mcp_config: Path | None = None, principles: str = "",
                 on_progress: Progress | None = None):
        self.cfg = cfg
        self.principles = principles
        self.workspace = workspace
        # Live progress: each tool call and message, as Claude works.
        self.on_progress = on_progress
        self.runner = runner or (lambda cmd, cwd, timeout, env: _default_runner(
            cmd, cwd, timeout, env, on_line=self._progress))
        self.mcp_config = mcp_config

    def build_command(self, prompt: str, session_id: str | None,
                      extra_dirs: list[Path] | None = None,
                      role: str = prompts.IMPLEMENTER, model: str | None = None) -> list[str]:
        cmd = [
            self.cfg.binary, "-p", prompt,
            # One event per line, so progress can be shown while Claude works;
            # the last event is the result.
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", self.cfg.permission_mode,
            "--append-system-prompt", prompts.with_principles(role, self.principles),
        ]
        if self.cfg.allowed_tools:
            cmd += ["--allowedTools", *self.cfg.allowed_tools]
        if self.cfg.disallowed_tools:
            cmd += ["--disallowedTools", *self.cfg.disallowed_tools]
        model = model or self.cfg.model
        if model:
            cmd += ["--model", model]
        if self.mcp_config:
            cmd += ["--mcp-config", str(self.mcp_config)]
        for d in extra_dirs or []:
            # Other repositories of a multi-repo feature.
            cmd += ["--add-dir", str(d)]
        if session_id and self.cfg.resume_session:
            cmd += ["--resume", session_id]
        return cmd

    def implement(self, request: str, spec: Spec, *, feedback: str | None = None,
                  session_id: str | None = None, extra_dirs: list[Path] | None = None,
                  env: dict[str, str] | None = None) -> ImplementationResult:
        if feedback:
            prompt = (
                f"The previous iteration of this task did not pass. Fix the issues below, "
                f"re-run the relevant tests, and summarise what you changed.\n\n"
                f"## Task\n\n{request}\n\n## Feedback\n\n{feedback}\n\n"
                + ("" if session_id and self.cfg.resume_session else spec.to_markdown())
            )
        else:
            prompt = (f"Implement the following task in this repository.\n\n## Task\n\n{request}\n\n"
                      f"{spec.to_markdown()}")
        if extra_dirs:
            prompt += ("\n\n## Repositories in this feature\n\nThe working directory is the primary "
                       "repository. Also change, where the specification says so:\n"
                       + "\n".join(f"- {d}" for d in extra_dirs) + "\n")
        return self._run(self.build_command(prompt, session_id, extra_dirs), env)

    def write_document(self, request: str, *, feedback: str | None = None,
                       session_id: str | None = None,
                       env: dict[str, str] | None = None) -> ImplementationResult:
        if feedback:
            prompt = ("Revise the design document of this task. Address the feedback below and "
                      f"summarise what you changed.\n\n## Task\n\n{request}\n\n## Feedback\n\n{feedback}")
        else:
            prompt = f"Write the design document this task asks for, in this repository.\n\n## Task\n\n{request}"
        return self._run(self.build_command(prompt, session_id, role=prompts.DOCUMENT_WRITER,
                                            model=self.cfg.design_model), env)

    def _run(self, cmd: list[str], env: dict[str, str] | None) -> ImplementationResult:
        try:
            proc = self.runner(cmd, self.workspace, self.cfg.timeout_seconds, env or {})
        except subprocess.TimeoutExpired:
            return ImplementationResult(False, f"Claude Code timed out after {self.cfg.timeout_seconds}s",
                                        timed_out=True)
        except FileNotFoundError:
            return ImplementationResult(False, f"Claude Code binary not found: {self.cfg.binary}")
        return self._parse(proc)

    def _progress(self, line: str) -> None:
        if self.on_progress:
            root = f"{self.workspace.resolve()}/"
            for message in describe(line):
                # Paths inside the repository read as repository paths.
                self.on_progress(message.replace(root, ""))

    @staticmethod
    def _parse(proc: subprocess.CompletedProcess) -> ImplementationResult:
        raw = proc.stdout or ""
        data: dict = {}
        # The result is the last event of the stream.
        for line in reversed(raw.strip().splitlines()):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type", "result") == "result":
                data = event
                break
        if not data:
            return ImplementationResult(False, f"Claude Code exited {proc.returncode}: "
                                               f"{(proc.stderr or raw)[-2000:]}", raw=raw)
        usage = Usage(
            input_tokens=(data.get("usage") or {}).get("input_tokens", 0) or 0,
            output_tokens=(data.get("usage") or {}).get("output_tokens", 0) or 0,
            cost_usd=float(data.get("total_cost_usd") or 0.0),
        )
        ok = proc.returncode == 0 and not data.get("is_error", False)
        return ImplementationResult(ok, str(data.get("result", "")), data.get("session_id"), usage, raw)
