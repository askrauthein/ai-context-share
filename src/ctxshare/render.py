"""Turn a Context into something a receiving agent can read.

Two shapes are produced:

* ``build_turns`` - strictly alternating user/assistant turns, used to write
  native session files (Claude Code, Codex) that can be resumed.
* ``to_markdown`` - a single handoff document, usable by any tool.

Both honour the same budget so an imported session does not blow the
receiving model's context window.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from .model import Context, Message

TOOL_NAMES = {
    "claude": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity",
}


@dataclass
class Budget:
    max_chars: int = 150_000  # whole transcript
    tool_chars: int = 1_500  # each tool input/output
    tools: str = "summary"  # full | summary | none


def _clip(text: str, limit: int) -> str:
    text = text.rstrip()
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n[... {omitted} chars omitted by ctxshare ...]\n{text[-tail:]}"


def _fence(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}\n{text}\n{fence}"


def _render_item(m: Message, budget: Budget) -> str:
    if m.kind == "text":
        return m.text.strip()
    if m.kind == "summary":
        return "[Summary of earlier conversation, written by the source tool]\n" + m.text.strip()
    if budget.tools == "none":
        return ""
    limit = 0 if budget.tools == "full" else budget.tool_chars
    body = _clip(m.text, limit)
    if m.kind == "tool_call":
        return f"[tool call: {m.tool_name or 'tool'}]\n{_fence(body)}"
    return f"[tool result{': ' + m.tool_name if m.tool_name else ''}]\n{_fence(body)}"


def build_turns(ctx: Context, budget: Budget) -> List[Tuple[str, str]]:
    """Collapse messages into alternating (role, text) turns.

    Human prompts become user turns; everything the agent did (prose, tool
    calls, tool output, summaries) is folded into the following assistant turn.
    The result always starts with a user turn and ends with an assistant turn.
    """
    turns: List[Tuple[str, List[str]]] = []
    for m in ctx.messages:
        role = "user" if (m.role == "user" and m.kind == "text") else "assistant"
        piece = _render_item(m, budget)
        if not piece:
            continue
        if turns and turns[-1][0] == role:
            turns[-1][1].append(piece)
        else:
            turns.append((role, [piece]))

    flat = [(r, "\n\n".join(parts)) for r, parts in turns]
    if not flat or flat[0][0] != "user":
        flat.insert(0, ("user", "(The session began without a user prompt.)"))
    if flat[-1][0] != "assistant":
        flat.append(("assistant", "(No reply was recorded for this prompt in the source session.)"))
    return _fit(flat, budget.max_chars)


def _fit(turns: List[Tuple[str, str]], max_chars: int) -> List[Tuple[str, str]]:
    total = sum(len(t) for _, t in turns)
    if max_chars <= 0 or total <= max_chars:
        return turns
    first = turns[0]
    room = max_chars - len(first[1])
    tail: List[Tuple[str, str]] = []
    for turn in reversed(turns[1:]):
        if room - len(turn[1]) < 0 and tail:
            break
        tail.insert(0, turn)
        room -= len(turn[1])
    dropped = len(turns) - 1 - len(tail)
    marker = f"[ctxshare: {dropped} earlier turns omitted to fit the context budget]"
    if tail and tail[0][0] == "user":
        merged = ("user", f"{first[1]}\n\n{marker}\n\n{tail[0][1]}")
        return [merged] + tail[1:]
    return [("user", f"{first[1]}\n\n{marker}")] + tail


def preamble(ctx: Context, target: str) -> str:
    src = TOOL_NAMES.get(ctx.source_tool, ctx.source_tool)
    lines = [
        f"[ctxshare] This conversation was imported from {src} so you can continue it in "
        f"{TOOL_NAMES.get(target, target)}.",
        f"- Source session: {ctx.source_id}",
    ]
    if ctx.title:
        lines.append(f"- Title: {ctx.title}")
    if ctx.cwd:
        lines.append(f"- Working directory: {ctx.cwd}")
    if ctx.project:
        lines.append(f"- Project: {ctx.project}")
    if ctx.updated_at:
        lines.append(f"- Last activity: {ctx.updated_at}")
    lines.append(
        "Tool calls and their output are shown as text, often shortened. Treat them as history: "
        "re-check files and state before acting on them."
    )
    for note in ctx.notes:
        lines.append(f"- Note: {note}")
    return "\n".join(lines)


def artifacts_block(ctx: Context, budget: Optional[Budget] = None) -> str:
    if not ctx.artifacts:
        return ""
    limit = budget.max_chars // 4 if budget and budget.max_chars > 0 else 0
    out = ["## Artifacts from the source session", ""]
    for a in ctx.artifacts:
        out.append(f"### {a.name}")
        if a.summary:
            out.append(f"_{a.summary.strip()}_")
        out.append("")
        out.append(_clip(a.content.strip(), limit))
        out.append("")
    return "\n".join(out)


def native_parts(ctx: Context, budget: Budget, target: str) -> Tuple[str, List[Tuple[str, str]]]:
    """(header, turns) for a resumable session; the header holds preamble and artifacts."""
    head = preamble(ctx, target)
    art = artifacts_block(ctx, budget)
    if art:
        head = f"{head}\n\n{art}"
    if not ctx.messages:
        return head, [
            ("user", f"Continue from the imported context: {ctx.title or ctx.source_id}"),
            ("assistant", "(Context imported above. The source tool had no conversation turns to carry over.)"),
        ]
    return head, build_turns(ctx, budget)


def native_turns(ctx: Context, budget: Budget, target: str) -> List[Tuple[str, str]]:
    """Turns for a resumable session, with the header leading the first user turn."""
    head, turns = native_parts(ctx, budget, target)
    if not ctx.messages:
        return [("user", head)] + turns[1:]
    turns[0] = ("user", f"{head}\n\n---\n\n{turns[0][1]}")
    return turns


def to_markdown(ctx: Context, budget: Budget, target: str = "any agent") -> str:
    src = TOOL_NAMES.get(ctx.source_tool, ctx.source_tool)
    out = [f"# Context handoff: {ctx.title or ctx.source_id}", "", preamble(ctx, target), ""]
    art = artifacts_block(ctx, budget)
    if art:
        out += [art, ""]
    if ctx.messages:
        out += ["## Conversation", ""]
        for role, text in build_turns(ctx, budget):
            who = "User" if role == "user" else f"Assistant ({src})"
            out += [f"### {who}", "", text, ""]
    return "\n".join(out).rstrip() + "\n"
