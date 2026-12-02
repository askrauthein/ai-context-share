"""Resolve pending links: find the session that was born from a handoff.

When ctxshare cannot create the target session itself (Antigravity, or any
tool with --handoff) it writes a handoff file and records a pending link. The
real session appears later, when the user opens the tool and sends the prompt.

* Claude Code / Codex: transcripts are readable, so the new session is the one
  whose transcript mentions the handoff file name. Exact.
* Antigravity: conversations are encrypted, so the candidates are the
  conversations that did not exist at handoff time and whose workspace (when
  known) is the handoff's workspace. One candidate is linked; several are left
  for the user to pick with ``ctxshare name link``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import List

from .adapters import antigravity, claude, codex
from .adapters.base import open_text
from .model import Session
from .registry import Pending, Registry


@dataclass
class Outcome:
    pending: Pending
    status: str  # linked | waiting | ambiguous
    candidates: List[Session] = field(default_factory=list)


def _mentions(path, marker: str, since: float) -> bool:
    try:
        if os.path.getmtime(path) < since - 1:
            return False
        with open_text(path) as fh:
            return marker in fh.read()
    except OSError:
        return False


def candidates(p: Pending) -> List[Session]:
    marker = os.path.basename(p.handoff)
    if p.tool == "claude":
        return [claude._summarize(f) for f in claude._files() if _mentions(f, marker, p.created_ts)]
    if p.tool == "codex":
        names = codex._thread_names()
        found = [codex._summarize(f, names) for f in codex._files() if _mentions(f, marker, p.created_ts)]
        return [s for s in found if s]
    if p.tool == "antigravity":
        known = set(json.loads(p.known_ids))
        here = os.path.realpath(p.cwd)
        new = [
            s
            for s in antigravity.list_sessions()
            if s.id not in known and (not s.cwd or os.path.realpath(s.cwd) == here)
        ]
        # The search index holds the prompts: the conversation that was asked to read
        # the handoff is the exact match. Fall back to "new in this workspace" when the
        # index has not caught up yet.
        exact = [s for s in new if any(marker in m.text for m in antigravity.chat_messages(s.id))]
        return exact or new
    return []


def known_ids(tool: str) -> List[str]:
    """Session ids that already exist, recorded when a pending link is created."""
    if tool == "antigravity":
        return [s.id for s in antigravity.list_sessions()]
    return []


def sync(reg: Registry, name: str = None) -> List[Outcome]:
    out = []
    taken = reg.all_session_names()
    for p in reg.pendings(name):
        found = []
        for s in candidates(p):
            owner = taken.get((s.tool, s.id))
            if owner == p.name:  # already linked by hand: nothing left to wait for
                reg.drop_pending(p.id)
                found = None
                break
            if owner is None:
                found.append(s)
        if found is None:
            out.append(Outcome(p, "linked"))
            continue
        if len(found) == 1:
            s = found[0]
            reg.resolve_pending(p, s.id, s.title, s.cwd)
            taken[(s.tool, s.id)] = p.name
            out.append(Outcome(p, "linked", found))
        else:
            out.append(Outcome(p, "ambiguous" if found else "waiting", found))
    return out
