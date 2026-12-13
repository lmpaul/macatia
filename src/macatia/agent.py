"""Translate Macatia sessions to CLI commands and normalize their final results."""

from __future__ import annotations

import json
import pathlib
from typing import Any

from .config import AgentProfile
from .sanitize import sanitized_text


MAX_RESULT_EXCERPT = 300


def session_prompt(engine: str, prompt: str) -> str:
    if engine != "claude":
        return prompt
    if prompt.startswith("$implement "):
        prompt = "/implement " + prompt.removeprefix("$implement ")
    return prompt


def claude_json_schema(schema_path: pathlib.Path) -> str:
    """Claude Code rejects the draft 2020-12 `$schema` URI that Codex accepts."""
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema.pop("$schema", None)
    return json.dumps(schema)


def agent_command(
    profile: AgentProfile,
    prompt: str,
    repository_root: pathlib.Path,
    schema_path: pathlib.Path,
    output_path: pathlib.Path,
) -> list[str]:
    if profile.engine == "codex":
        return [
            "codex", "exec", "--model", profile.name,
            "-c", f'model_reasoning_effort="{profile.reasoning_effort}"',
            "--dangerously-bypass-approvals-and-sandbox",
            "--cd", str(repository_root),
            "--output-schema", str(schema_path),
            "--output-last-message", str(output_path), prompt,
        ]
    return [
        "claude", "-p", "--model", profile.name,
        "--effort", profile.reasoning_effort,
        "--dangerously-skip-permissions",
        # Claude Code waits for a scheduled wakeup before it exits, and the reply to it
        # replaces the session's structured result. The flag takes several values: keep
        # another flag after it, or it takes the prompt as a tool name.
        "--disallowedTools", "ScheduleWakeup",
        "--output-format", "json",
        "--json-schema", claude_json_schema(schema_path),
        "--append-system-prompt",
        "Read and follow AGENTS.md in the repository and applicable directories. "
        "Work in the current repository; leave pushing and GitHub mutations to Macatia.",
        prompt,
    ]


def engine_help_command_and_flags(
    engine: str, schema_path: pathlib.Path
) -> tuple[list[str], list[str]]:
    """The help command and the flags agent_command passes to engine, read from a sample command so they cannot drift."""
    # Only the engine matters: every profile passes the same flags.
    profile = AgentProfile("model", "Model", "medium", engine)
    command = agent_command(profile, "prompt", pathlib.Path("repository"), schema_path, pathlib.Path("result.json"))
    flags = [arg for arg in command if arg.startswith("-")]
    return [*command[:command.index(flags[0])], "--help"], flags


def missing_result_detail(envelope: dict[str, Any]) -> str:
    """How the session ended, on one line: this reaches GitHub comments and run.json."""
    details = [
        f"{field}={envelope[field]}"
        for field in ("subtype", "terminal_reason", "stop_reason", "num_turns", "result_index")
        if envelope.get(field) is not None
    ]
    if envelope.get("result") is not None:
        # Redact before cutting, so that no secret is cut into a form redaction misses.
        excerpt = " ".join(sanitized_text(str(envelope["result"])).split())
        if len(excerpt) > MAX_RESULT_EXCERPT:
            excerpt = excerpt[:MAX_RESULT_EXCERPT] + "…"
        # A code span keeps mentions and cut Markdown or HTML inert on GitHub.
        excerpt = excerpt.replace("`", "'")
        details.append(f"result=`{excerpt}`" if excerpt else "result is empty")
    return f": {', '.join(details)}" if details else ""


def write_agent_result(engine: str, stdout: str, output_path: pathlib.Path) -> None:
    """Claude wraps its schema result; Codex already writes the result file."""
    if engine != "claude":
        return
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise ValueError("Claude Code did not return valid JSON output") from error
    if not isinstance(envelope, dict):
        raise ValueError("Claude Code output is not an object")
    if envelope.get("is_error"):
        raise ValueError("Claude Code reported an error; inspect retained session output")
    result = envelope.get("structured_output")
    if not isinstance(result, dict):
        raise ValueError(
            "Claude Code did not return a structured_output object" + missing_result_detail(envelope)
        )
    output_path.write_text(json.dumps(result), encoding="utf-8")
