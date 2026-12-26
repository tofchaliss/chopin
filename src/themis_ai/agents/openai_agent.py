"""OpenAI architecture / review agent.

Four roles (architect, code reviewer, security reviewer, final approver) and
the design reviewer, selected by prompt. Design work (specification, design
review) uses the design model at the highest effort, in the background; code
reviews use the code-review model. Outputs are constrained with JSON schemas so
the orchestrator gets typed verdicts; each review writes its full reasoning
(`analysis`) before them.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from ..config import OpenAIConfig
from . import prompts
from .base import SEVERITIES, Finding, Review, ReviewKind, Spec, Usage

_STR_LIST = {"type": "array", "items": {"type": "string"}}

SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "requirements": _STR_LIST,
        "design": {"type": "string"},
        "files_to_change": _STR_LIST,
        "acceptance_criteria": _STR_LIST,
        "test_plan": _STR_LIST,
        "risks": _STR_LIST,
        "open_questions": _STR_LIST,
        "repositories": _STR_LIST,
    },
    "required": ["summary", "requirements", "design", "files_to_change",
                 "acceptance_criteria", "test_plan", "risks", "open_questions", "repositories"],
}

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        # First, so the model reasons in full before it rules.
        "analysis": {"type": "string"},
        "verdict": {"type": "string", "enum": ["accept", "reject"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": SEVERITIES},
                    "file": {"type": "string"},
                    "message": {"type": "string"},
                    "required_change": {"type": "string"},
                },
                "required": ["severity", "file", "message", "required_change"],
            },
        },
    },
    "required": ["analysis", "verdict", "summary", "findings"],
}


class OpenAIArchitectReviewer:
    def __init__(self, cfg: OpenAIConfig, client: Any | None = None, target_notes: str = "",
                 principles: str = ""):
        self.cfg = cfg
        self.target_notes = target_notes
        self.principles = principles
        if client is None:
            try:
                from openai import OpenAI
            except ImportError as e:  # pragma: no cover - depends on install extras
                raise RuntimeError("install the 'openai' extra: pip install chopin[openai]") from e
            api_key = os.environ.get(cfg.api_key_env)
            if not api_key:
                raise RuntimeError(f"{cfg.api_key_env} is not set")
            client = OpenAI(api_key=api_key, timeout=cfg.timeout_seconds)
        self.client = client

    def _role(self, instructions: str) -> str:
        return prompts.with_target(prompts.with_principles(instructions, self.principles),
                                   self.target_notes)

    def design(self, request: str, repo_context: str) -> Spec:
        data, usage = self._call(
            self._role(prompts.ARCHITECT),
            f"## Request\n\n{request}\n\n## Repository context\n\n{repo_context}",
            "implementation_spec", SPEC_SCHEMA, design=True,
        )
        return Spec(**data, usage=usage)

    def review(self, kind: ReviewKind, request: str, spec: Spec, diff: str, checks: str) -> Review:
        diff = _truncate(diff, self.cfg.diff_budget_chars)
        data, usage = self._call(
            self._role(prompts.REVIEW_PROMPTS[kind.value]),
            f"## Original request\n\n{request}\n\n{spec.to_markdown()}\n\n"
            f"## Check results\n\n{checks}\n\n## Diff\n\n```diff\n{diff}\n```",
            f"{kind.value}_review", REVIEW_SCHEMA,
        )
        return Review(
            kind=kind,
            accepted=data["verdict"] == "accept",
            summary=data["summary"],
            findings=[Finding(**f) for f in data["findings"]],
            usage=usage,
            analysis=data.get("analysis", ""),
        )

    def review_document(self, request: str, documents: str, diff: str,
                        repo_context: str) -> Review:
        data, usage = self._call(
            self._role(prompts.DESIGN_REVIEW),
            f"## Request\n\n{request}\n\n## The documents as they stand\n\n{documents}\n\n"
            f"## What this task changed\n\n```diff\n{_truncate(diff, self.cfg.diff_budget_chars)}\n```"
            f"\n\n## Repository context\n\n{repo_context}",
            "design_review", REVIEW_SCHEMA, design=True,
        )
        return Review(
            kind=ReviewKind.DESIGN,
            accepted=data["verdict"] == "accept",
            summary=data["summary"],
            findings=[Finding(**f) for f in data["findings"]],
            usage=usage,
            analysis=data.get("analysis", ""),
        )

    def _call(self, instructions: str, content: str, name: str,
              schema: dict[str, Any], *, design: bool = False) -> tuple[dict[str, Any], Usage]:
        model = self.cfg.design_model if design else self.cfg.model
        effort = self.cfg.design_reasoning_effort if design else self.cfg.reasoning_effort
        extra = {"reasoning": {"effort": effort}} if effort else {}
        if design:
            # A long think runs in the background and is polled: no HTTP request
            # is held open for the whole of it.
            extra["background"] = True
        resp = self.client.responses.create(
            model=model,
            instructions=instructions,
            input=content,
            text={"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
            **extra,
        )
        deadline = time.monotonic() + self.cfg.design_timeout_seconds
        while getattr(resp, "status", None) in ("queued", "in_progress"):
            if time.monotonic() > deadline:
                self.client.responses.cancel(resp.id)
                raise RuntimeError(f"OpenAI {name} took longer than {self.cfg.design_timeout_seconds}s")
            time.sleep(self.cfg.poll_seconds)
            resp = self.client.responses.retrieve(resp.id)
        status = getattr(resp, "status", None)
        if status not in (None, "completed"):
            detail = getattr(resp, "error", None) or getattr(resp, "incomplete_details", None)
            raise RuntimeError(f"OpenAI {name} ended {status}: {detail}")
        usage = Usage()
        if getattr(resp, "usage", None) is not None:
            usage.input_tokens = getattr(resp.usage, "input_tokens", 0) or 0
            usage.output_tokens = getattr(resp.usage, "output_tokens", 0) or 0
        try:
            return json.loads(resp.output_text), usage
        except (json.JSONDecodeError, TypeError) as e:
            raise RuntimeError(f"OpenAI returned non-JSON output for {name}: {resp.output_text!r:.500}") from e


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[... truncated {len(text) - limit} characters ...]"
