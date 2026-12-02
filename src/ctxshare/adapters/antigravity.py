"""Antigravity: ~/.gemini/antigravity

* conversations/<id>.pb   - the conversation itself; encrypted at rest, not readable.
* brain/<id>/*.md         - the agent's artifacts (task.md, implementation_plan.md,
                            walkthrough.md, ...) with <name>.metadata.json beside them.
* agyhub_summaries_proto.pb - plain protobuf with each conversation's title and
                            workspace URI.

Export therefore carries titles, workspace and artifacts, not the chat turns.
Import cannot write an encrypted conversation, so it writes a handoff file into
the workspace and prints the prompt that makes the agent read it.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from ..model import Artifact, Context, Session
from ..render import Budget, to_markdown
from .base import pick, ts_to_iso

NAME = "antigravity"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def root() -> Path:
    base = os.environ.get("CTXSHARE_ANTIGRAVITY_DIR") or "~/.gemini/antigravity"
    return Path(os.path.expanduser(base))


# --- minimal protobuf wire-format reader (no schema needed) -----------------


def _varint(buf: bytes, i: int) -> Tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _fields(buf: bytes) -> List[Tuple[int, int, object]]:
    """Parse one message; raise ValueError if ``buf`` is not valid protobuf."""
    out = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise ValueError("field 0")
        if wire == 0:
            val, i = _varint(buf, i)
        elif wire == 1:
            val, i = buf[i : i + 8], i + 8
        elif wire == 2:
            n, i = _varint(buf, i)
            if i + n > len(buf):
                raise ValueError("length overflow")
            val, i = buf[i : i + n], i + n
        elif wire == 5:
            val, i = buf[i : i + 4], i + 4
        else:
            raise ValueError(f"wire type {wire}")
        out.append((field, wire, val))
    return out


def _strings(buf: bytes, depth: int = 0) -> List[str]:
    """Every printable string in ``buf``, in order, descending into submessages."""
    found: List[str] = []
    try:
        fields = _fields(buf)
    except ValueError:
        return found
    for _field, wire, val in fields:
        if wire != 2:
            continue
        sub = []
        if depth < 8 and val:
            sub = _strings(val, depth + 1)
        if sub:
            found.extend(sub)
            continue
        try:
            text = val.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text and text.isprintable():
            found.append(text)
    return found


def _summaries() -> Dict[str, Tuple[str, Optional[str]]]:
    """conversation id -> (title, workspace path)."""
    path = root() / "agyhub_summaries_proto.pb"
    out: Dict[str, Tuple[str, Optional[str]]] = {}
    try:
        top = _fields(path.read_bytes())
    except (OSError, ValueError):
        return out
    for _field, wire, val in top:
        if wire != 2:
            continue
        strings = _strings(val)
        ids = [s for s in strings if UUID.match(s)]
        if not ids:
            continue
        title = next((s for s in strings if not UUID.match(s) and " " in s and "://" not in s), "")
        uri = next((s for s in strings if s.startswith("file://")), None)
        workspace = unquote(urlparse(uri).path) if uri else None
        out[ids[0]] = (title, workspace)
    return out


# --- listing and export ------------------------------------------------------


def _artifact_files(conv_dir: Path) -> Iterator[Path]:
    for p in sorted(conv_dir.glob("*")):
        if p.is_file() and p.suffix in (".md", ".txt") and ".resolved" not in p.name:
            yield p


def list_sessions() -> List[Session]:
    summaries = _summaries()
    ids = set(summaries)
    for sub in ("conversations", "brain"):
        d = root() / sub
        if d.is_dir():
            ids.update(p.stem if p.is_file() else p.name for p in d.iterdir() if UUID.match(p.stem))
    out = []
    for cid in ids:
        title, workspace = summaries.get(cid, ("", None))
        brain = root() / "brain" / cid
        # Directory mtimes get reset by Antigravity's migrations; artifact metadata is reliable.
        stamps = []
        if brain.is_dir():
            for meta in brain.glob("*.metadata.json"):
                try:
                    stamps.append(json.loads(meta.read_text()).get("updatedAt") or "")
                except (OSError, ValueError):
                    continue
        stamps = [s[:19] + "Z" for s in stamps if s]
        pb = root() / "conversations" / f"{cid}.pb"
        mtimes = [pb.stat().st_mtime] if pb.exists() else []
        if not title and brain.is_dir():
            for f in _artifact_files(brain):
                first = f.read_text(errors="replace").strip().splitlines()[:1]
                if first:
                    title = first[0].lstrip("# ").strip()
                    break
        out.append(
            Session(
                NAME,
                cid,
                (title or "(untitled)")[:120],
                workspace,
                max(stamps) if stamps else (ts_to_iso(max(mtimes)) if mtimes else None),
                str(brain) if brain.is_dir() else None,
            )
        )
    return out


def load(selector: str, cwd: Optional[str] = None) -> Context:
    session = pick(list_sessions(), selector, cwd)
    ctx = Context(
        source_tool=NAME,
        source_id=session.id,
        title=session.title,
        cwd=session.cwd,
        updated_at=session.updated_at,
    )
    brain = root() / "brain" / session.id
    if brain.is_dir():
        for f in _artifact_files(brain):
            meta = {}
            meta_path = f.with_name(f.name + ".metadata.json")
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text())
                except ValueError:
                    meta = {}
            ctx.artifacts.append(
                Artifact(
                    name=f.name,
                    content=f.read_text(errors="replace"),
                    kind=(meta.get("artifactType") or "").replace("ARTIFACT_TYPE_", "").lower() or None,
                    summary=meta.get("summary"),
                    updated_at=meta.get("updatedAt"),
                )
            )
    ctx.notes.append(
        "Antigravity stores the chat itself encrypted; this export holds the conversation's "
        "title, workspace and the agent's artifacts (task list, plan, walkthrough), not the chat turns."
    )
    if not ctx.artifacts:
        ctx.notes.append("This conversation has no artifacts on disk, so only its title and workspace were exported.")
    return ctx


# --- import ------------------------------------------------------------------


def write(ctx: Context, cwd: str, budget: Budget) -> Dict[str, str]:
    return write_handoff(ctx, cwd, budget, NAME)


def write_handoff(ctx: Context, cwd: str, budget: Budget, target: str) -> Dict[str, str]:
    """Write a Markdown handoff inside the workspace; works for any agent."""
    out_dir = Path(cwd) / ".ctxshare"
    out_dir.mkdir(parents=True, exist_ok=True)
    gitignore = out_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*\n")
    path = out_dir / f"{ctx.source_tool}-{ctx.source_id[:8]}.md"
    path.write_text(to_markdown(ctx, budget, target), encoding="utf-8")
    rel = os.path.relpath(path, cwd)
    prompt = (
        f"Read {rel} in full. It is the transcript of a previous session in another AI tool. "
        "Summarize the goal, what was done and what is still open, then wait for my next instruction."
    )
    return {"id": path.stem, "path": str(path), "prompt": prompt}
