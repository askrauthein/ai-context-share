"""Claude Code: ~/.claude/projects/<cwd-slug>/<session-id>.jsonl

Each line is a JSON record. Conversation records (type user/assistant) form a
tree through uuid/parentUuid; rewinds create branches, so the live
conversation is the chain that ends at the last record.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from ..model import Context, Message, Session
from ..render import Budget, native_turns
from .base import now_iso, pick, ts_to_iso

NAME = "claude"
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
COMMAND = re.compile(r"<command-name>(.*?)</command-name>.*?(?:<command-args>(.*?)</command-args>)?", re.S)
SKIP_PREFIXES = ("<local-command-", "<command-message>", "Caveat: The messages below")


def root() -> Path:
    base = os.environ.get("CTXSHARE_CLAUDE_DIR") or os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    return Path(os.path.expanduser(base))


def slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _files() -> Iterator[Path]:
    projects = root() / "projects"
    if projects.is_dir():
        yield from projects.glob("*/*.jsonl")


def _clean_user_text(text: str) -> str:
    m = COMMAND.search(text)
    if m and text.lstrip().startswith(("<command-name>", "<command-message>")):
        return f"{m.group(1).strip()} {(m.group(2) or '').strip()}".strip()
    if text.lstrip().startswith(SKIP_PREFIXES):
        return ""
    return REMINDER.sub("", text).strip()


def _first_prompt(rec: dict) -> str:
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
        return ""
    content = rec.get("message", {}).get("content")
    if isinstance(content, str):
        return _clean_user_text(content)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = _clean_user_text(block.get("text", ""))
                if text:
                    return text
    return ""


def _summarize(path: Path) -> Session:
    cwd = None
    title = None
    prompt = ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"custom-title"' in line:
                try:
                    title = json.loads(line).get("customTitle") or title
                except ValueError:
                    pass
                continue
            if cwd and prompt:
                continue
            if '"cwd"' not in line and '"type":"user"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            cwd = cwd or rec.get("cwd")
            prompt = prompt or _first_prompt(rec)
    mtime = path.stat().st_mtime
    return Session(
        tool=NAME,
        id=path.stem,
        title=(title or prompt.splitlines()[0] if (title or prompt) else "(untitled)")[:120],
        cwd=cwd,
        updated_at=ts_to_iso(mtime),
        path=str(path),
    )


def list_sessions() -> List[Session]:
    out = []
    for path in _files():
        try:
            out.append(_summarize(path))
        except OSError:
            continue
    return out


def _chain(records: List[dict]) -> List[dict]:
    by_id: Dict[str, dict] = {r["uuid"]: r for r in records if r.get("uuid")}
    convo = [r for r in records if r.get("type") in ("user", "assistant") and not r.get("isSidechain")]
    if not convo:
        return []
    chain = []
    seen = set()
    node: Optional[dict] = convo[-1]
    while node is not None and node["uuid"] not in seen:
        seen.add(node["uuid"])
        if node.get("type") in ("user", "assistant"):
            chain.append(node)
        parent = node.get("parentUuid") or node.get("logicalParentUuid")
        node = by_id.get(parent) if parent else None
    chain.reverse()
    # A broken chain (missing parents) would silently drop history: fall back to file order.
    if len(chain) < len(convo) * 0.5:
        return convo
    return chain


def _tool_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif block.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def load(selector: str, cwd: Optional[str] = None) -> Context:
    session = pick(list_sessions(), selector, cwd)
    records = []
    with open(session.path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue

    ctx = Context(source_tool=NAME, source_id=session.id, title=session.title, cwd=session.cwd)
    tool_names: Dict[str, str] = {}
    last_msg_id = None
    for rec in _chain(records):
        ts = rec.get("timestamp")
        ctx.created_at = ctx.created_at or ts
        ctx.updated_at = ts or ctx.updated_at
        msg = rec.get("message") or {}
        content = msg.get("content")
        if rec["type"] == "assistant":
            ctx.model = msg.get("model") if msg.get("model") != "<synthetic>" else ctx.model
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            for block in blocks:
                kind = block.get("type")
                if kind == "text" and block.get("text", "").strip():
                    # Streaming splits one API message into several records; join adjacent text.
                    prev = ctx.messages[-1] if ctx.messages else None
                    if prev and prev.role == "assistant" and prev.kind == "text" and last_msg_id == msg.get("id"):
                        prev.text += "\n\n" + block["text"]
                    else:
                        ctx.messages.append(Message("assistant", block["text"], timestamp=ts))
                elif kind in ("tool_use", "server_tool_use"):
                    tool_names[block.get("id", "")] = block.get("name", "tool")
                    ctx.messages.append(
                        Message(
                            "assistant",
                            json.dumps(block.get("input", {}), ensure_ascii=False, indent=1),
                            kind="tool_call",
                            tool_name=block.get("name"),
                            timestamp=ts,
                        )
                    )
            last_msg_id = msg.get("id")
            continue

        last_msg_id = None
        if rec.get("isMeta"):
            continue
        if rec.get("isCompactSummary"):
            ctx.messages.append(Message("user", _tool_text(content), kind="summary", timestamp=ts))
            continue
        if isinstance(content, str):
            text = _clean_user_text(content)
            if text:
                ctx.messages.append(Message("user", text, timestamp=ts))
            continue
        for block in content or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                ctx.messages.append(
                    Message(
                        "user",
                        _tool_text(block.get("content")),
                        kind="tool_result",
                        tool_name=tool_names.get(block.get("tool_use_id", "")),
                        timestamp=ts,
                    )
                )
            elif block.get("type") == "text":
                text = _clean_user_text(block.get("text", ""))
                if text:
                    ctx.messages.append(Message("user", text, timestamp=ts))
            elif block.get("type") == "image":
                ctx.messages.append(Message("user", "[image attached]", timestamp=ts))
    return ctx


def _claude_version() -> str:
    newest = sorted(_files(), key=lambda p: p.stat().st_mtime, reverse=True)[:1]
    for path in newest:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 200:
                    break
                if '"version"' in line:
                    try:
                        v = json.loads(line).get("version")
                    except ValueError:
                        continue
                    if v:
                        return v
    return "2.0.0"


def write(ctx: Context, cwd: str, budget: Budget) -> Dict[str, str]:
    """Write a resumable Claude Code transcript for ``cwd``."""
    session_id = str(uuid.uuid4())
    target_dir = root() / "projects" / slug(cwd)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{session_id}.jsonl"

    turns = native_turns(ctx, budget, NAME)
    version = _claude_version()

    parent = None
    lines = []
    for role, text in turns:
        rec_id = str(uuid.uuid4())
        base = {
            "parentUuid": parent,
            "isSidechain": False,
            "userType": "external",
            "cwd": cwd,
            "sessionId": session_id,
            "version": version,
            "type": role,
            "uuid": rec_id,
            "timestamp": now_iso(),
        }
        if role == "user":
            base["message"] = {"role": "user", "content": text}
        else:
            base["message"] = {
                "id": "msg_ctxshare_" + uuid.uuid4().hex[:20],
                "type": "message",
                "role": "assistant",
                "model": "<synthetic>",
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            }
        lines.append(base)
        parent = rec_id

    title = f"[{ctx.source_tool}] {ctx.title or ctx.source_id}"[:120]
    lines.append({"type": "custom-title", "customTitle": title, "sessionId": session_id})
    with open(path, "w", encoding="utf-8") as fh:
        for rec in lines:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.chmod(path, 0o600)
    return {
        "id": session_id,
        "path": str(path),
        "native": True,
        "resume": f"cd {_shq(cwd)} && claude --resume {session_id}",
    }


def _shq(s: str) -> str:
    import shlex

    return shlex.quote(s)
