"""Codex (CLI, IDE extension and desktop app): ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl

Each line is {"timestamp", "type", "payload"}. The first is ``session_meta``.
``response_item`` lines are what the model sees; ``event_msg`` lines drive the
UI (the user's typed prompt arrives as event_msg/user_message). Thread titles
live in session_index.jsonl and in the ``threads`` table of state_*.sqlite.
"""

from __future__ import annotations

import json
import os
import random
import shlex
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from ..model import Context, Message, Session
from ..render import Budget, native_parts
from .base import now_iso, open_text, pick, ts_to_iso

NAME = "codex"
INJECTED_PREFIXES = (
    "<environment_context",
    "<user_instructions",
    "# AGENTS.md instructions",
    "<permissions instructions",
    "<collaboration_mode",
    "<user_shell_command",
    "<turn_aborted",
    "<skill",
)


def root() -> Path:
    base = os.environ.get("CTXSHARE_CODEX_DIR") or os.environ.get("CODEX_HOME") or "~/.codex"
    return Path(os.path.expanduser(base))


def _files() -> Iterator[Path]:
    for sub in ("sessions", "archived_sessions"):
        d = root() / sub
        if d.is_dir():
            yield from d.rglob("rollout-*.jsonl")
            yield from d.rglob("rollout-*.jsonl.zst")  # compressed by newer Codex versions


def _thread_names() -> Dict[str, str]:
    """Thread titles: the sqlite ``threads`` table (name, else title), then session_index.jsonl."""
    names: Dict[str, str] = {}
    for db in sorted(root().glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
                name_col = "name" if "name" in cols else "NULL"
                for tid, name, title in con.execute(f"SELECT id, {name_col}, title FROM threads"):
                    label = (name or title or "").strip()
                    if label:
                        names[tid] = label
            finally:
                con.close()
        except sqlite3.Error:
            continue
    index = root() / "session_index.jsonl"
    if index.exists():
        with open(index, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("id") and rec.get("thread_name"):
                    names[rec["id"]] = rec["thread_name"]
    return names


def _summarize(path: Path, names: Dict[str, str]) -> Optional[Session]:
    sid = cwd = None
    prompt = ""
    with open_text(path) as fh:
        for i, line in enumerate(fh):
            if i == 0:
                try:
                    meta = json.loads(line)
                except ValueError:
                    return None
                payload = meta.get("payload") or {}
                if meta.get("type") != "session_meta":
                    return None
                sid, cwd = payload.get("id"), payload.get("cwd")
                if sid in names:
                    break
                continue
            if '"user_message"' in line or ('"role":"user"' in line and '"response_item"' in line):
                try:
                    payload = json.loads(line)["payload"]
                except (ValueError, KeyError):
                    continue
                if payload.get("type") == "user_message":
                    prompt = payload.get("message", "")
                elif payload.get("type") == "message":
                    # Compressed rollouts drop the UI events; the prompt is still in the model input.
                    text = "\n".join(c.get("text", "") for c in payload.get("content") or [] if isinstance(c, dict))
                    prompt = "" if _injected(text) else text
                if prompt.strip():
                    break
            if i > 400:
                break
    if not sid:
        return None
    raw = names.get(sid) or prompt
    title = next((line.strip() for line in raw.splitlines() if line.strip()), "(untitled)")
    return Session(NAME, sid, title[:120], cwd, ts_to_iso(path.stat().st_mtime), str(path))


def list_sessions() -> List[Session]:
    names = _thread_names()
    by_id: Dict[str, Session] = {}
    for path in _files():
        try:
            s = _summarize(path, names)
        except Exception:  # unreadable or corrupt (including bad .zst): skip, never break the listing
            continue
        # During Codex's compression migration a rollout can exist as .jsonl and .jsonl.zst.
        if s and (s.id not in by_id or (s.updated_at or "") > (by_id[s.id].updated_at or "")):
            by_id[s.id] = s
    return list(by_id.values())


def _injected(text: str) -> bool:
    return text.lstrip().startswith(INJECTED_PREFIXES)


def _output_text(output) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        if "content" in output:
            return _output_text(output["content"])
        return json.dumps(output, ensure_ascii=False)
    if isinstance(output, list):
        return "\n".join(
            p.get("text", "") if isinstance(p, dict) else str(p) for p in output
        )
    return str(output)


def load(selector: str, cwd: Optional[str] = None) -> Context:
    session = pick(list_sessions(), selector, cwd)
    records = []
    with open_text(session.path) as fh:
        for line in fh:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue

    ctx = Context(source_tool=NAME, source_id=session.id, title=session.title, cwd=session.cwd)
    has_events = any(
        r.get("type") == "event_msg" and (r.get("payload") or {}).get("type") == "user_message" for r in records
    )
    calls: Dict[str, str] = {}
    for rec in records:
        ts = rec.get("timestamp")
        rtype = rec.get("type")
        p = rec.get("payload") or {}
        ptype = p.get("type") if isinstance(p, dict) else None
        if rtype == "session_meta":
            ctx.created_at = p.get("timestamp") or ts
            continue
        if rtype == "turn_context":
            ctx.model = p.get("model") or ctx.model
            continue
        ctx.updated_at = ts or ctx.updated_at
        if rtype == "compacted":
            ctx.messages.append(Message("user", p.get("message", ""), kind="summary", timestamp=ts))
            continue
        if rtype == "event_msg":
            if ptype == "user_message" and p.get("message", "").strip():
                text = p["message"].strip()
                if p.get("images") or p.get("local_images"):
                    text += "\n[image attached]"
                ctx.messages.append(Message("user", text, timestamp=ts))
            continue
        if rtype != "response_item":
            continue
        if ptype == "message":
            role = p.get("role")
            text = "\n".join(
                c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict) and "text" in c
            ).strip()
            if not text:
                continue
            if role == "assistant":
                ctx.messages.append(Message("assistant", text, timestamp=ts))
            elif role == "user" and not has_events and not _injected(text):
                ctx.messages.append(Message("user", text, timestamp=ts))
        elif ptype in ("function_call", "custom_tool_call"):
            calls[p.get("call_id", "")] = p.get("name", "tool")
            args = p.get("arguments") if ptype == "function_call" else p.get("input")
            try:
                args = json.dumps(json.loads(args), ensure_ascii=False, indent=1)
            except (TypeError, ValueError):
                pass
            ctx.messages.append(
                Message("assistant", str(args or ""), kind="tool_call", tool_name=p.get("name"), timestamp=ts)
            )
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            ctx.messages.append(
                Message(
                    "user",
                    _output_text(p.get("output")),
                    kind="tool_result",
                    tool_name=calls.get(p.get("call_id", "")),
                    timestamp=ts,
                )
            )
        elif ptype == "local_shell_call":
            ctx.messages.append(
                Message(
                    "assistant",
                    json.dumps(p.get("action", {}), ensure_ascii=False),
                    kind="tool_call",
                    tool_name="shell",
                    timestamp=ts,
                )
            )
        elif ptype == "web_search_call":
            ctx.messages.append(
                Message(
                    "assistant",
                    json.dumps(p.get("action", {}), ensure_ascii=False),
                    kind="tool_call",
                    tool_name="web_search",
                    timestamp=ts,
                )
            )
    return ctx


def uuid7() -> str:
    ms = int(time.time() * 1000)
    rand = random.getrandbits(74)
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= ((rand >> 62) & 0xFFF) << 64
    value |= 0b10 << 62
    value |= rand & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


def _cli_version() -> str:
    try:
        data = json.loads((root() / "version.json").read_text())
        return data.get("latest_version") or data.get("version") or "0.0.0"
    except (OSError, ValueError, AttributeError):
        return "0.0.0"


def _register_thread(thread: Dict[str, object]) -> Optional[str]:
    """Add the thread to Codex's sqlite index so resume pickers show it.

    Returns None on success or a reason string when the index was skipped.
    Unknown columns are ignored and missing NOT NULL columns are copied from the
    newest existing thread, so this survives schema drift between versions.
    """
    dbs = sorted(root().glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dbs:
        return "no state_*.sqlite found"
    try:
        con = sqlite3.connect(str(dbs[0]), timeout=5)
        try:
            cols = {r[1]: r for r in con.execute("PRAGMA table_info(threads)")}
            if not cols:
                return "threads table not found"
            row = con.execute("SELECT * FROM threads ORDER BY updated_at DESC LIMIT 1").fetchone()
            template = dict(zip([c[0] for c in con.execute("SELECT * FROM threads LIMIT 0").description], row or []))
            values = {k: v for k, v in thread.items() if k in cols}
            for name, (_, _, _ctype, notnull, default, _pk) in cols.items():
                if name in values or not notnull or default is not None:
                    continue
                if name in template and template[name] is not None:
                    values[name] = template[name]
                else:
                    return f"cannot fill required column {name!r}"
            names = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            with con:
                con.execute(f"INSERT INTO threads ({names}) VALUES ({marks})", list(values.values()))
        finally:
            con.close()
    except sqlite3.Error as exc:
        return f"sqlite error: {exc}"
    return None


def write(ctx: Context, cwd: str, budget: Budget, index: bool = True) -> Dict[str, str]:
    """Write a resumable Codex rollout for ``cwd``."""
    thread_id = uuid7()
    now = datetime.now()
    day_dir = root() / "sessions" / now.strftime("%Y/%m/%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{thread_id}.jsonl"

    # The header goes in a developer message, not the first user message: Codex titles a
    # thread after its first user message, so the header would become the thread's name.
    head, turns = native_parts(ctx, budget, NAME)
    stamp = now_iso()
    title = f"[{ctx.source_tool}] {ctx.title or ctx.source_id}"[:120]

    lines: List[dict] = [
        {
            "timestamp": stamp,
            "type": "session_meta",
            "payload": {
                "id": thread_id,
                "timestamp": stamp,
                "cwd": cwd,
                "originator": "ctxshare",
                "cli_version": _cli_version(),
                "source": "cli",
                "model_provider": "openai",
            },
        }
    ]
    lines.append(
        {
            "timestamp": stamp,
            "type": "response_item",
            "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": head}]},
        }
    )
    for role, text in turns:
        if role == "user":
            lines.append(
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            )
            lines.append(
                {
                    "timestamp": stamp,
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": text, "images": []},
                }
            )
        else:
            lines.append(
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    },
                }
            )
            lines.append(
                {"timestamp": stamp, "type": "event_msg", "payload": {"type": "agent_message", "message": text}}
            )
    with open(path, "w", encoding="utf-8") as fh:
        for rec in lines:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    result = {
        "id": thread_id,
        "path": str(path),
        "native": True,
        "resume": f"cd {shlex.quote(cwd)} && codex resume {thread_id}",
    }
    if not index:
        result["index"] = "skipped (--no-index)"
        return result

    with open(root() / "session_index.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": thread_id, "thread_name": title, "updated_at": stamp}) + "\n")
    epoch = int(time.time())
    first_prompt = ctx.user_prompts()[0].text if ctx.user_prompts() else title
    problem = _register_thread(
        {
            "id": thread_id,
            "rollout_path": str(path),
            "created_at": epoch,
            "updated_at": epoch,
            "source": "cli",
            "cwd": cwd,
            "title": title,
            "first_user_message": first_prompt[:500],
            "preview": title,
            "has_user_event": 1,
            "cli_version": _cli_version(),
        }
    )
    result["index"] = "session_index.jsonl + state db" if problem is None else f"session_index.jsonl only ({problem})"
    return result
