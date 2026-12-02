"""Find contexts by any key: a session id of any tool, a shared name, a title, a path.

The key is matched, case-insensitively, against:

* id      - session ids of every tool (full id, prefix or fragment)
* source  - the session an imported session was created from (registry)
* name    - shared names and their descriptions (registry)
* title   - session titles
* cwd     - workspace paths
* content - with ``deep``: the transcript / artifact text itself, which also
            catches imports that were never named (their header cites the source id)

A hit that belongs to a shared name brings the whole name along, so looking up
any one tool's id shows the matching session in every other tool.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .adapters import ADAPTERS, antigravity
from .adapters.base import open_text
from .model import Session
from .registry import Link, Pending, Registry


@dataclass
class Hit:
    tool: str
    session_id: str
    title: str = ""
    cwd: Optional[str] = None
    updated_at: Optional[str] = None
    name: Optional[str] = None
    source: Optional[str] = None  # "<tool> <id>" for imported sessions
    on_disk: bool = True
    matched: List[str] = field(default_factory=list)


@dataclass
class NameGroup:
    name: str
    description: str
    hits: List[Hit]
    pending: List[Pending]
    matched: bool  # did any of its members (or the name itself) match


@dataclass
class Result:
    key: str
    groups: List[NameGroup]
    unnamed: List[Hit]


def _contains(value: Optional[str], key: str) -> bool:
    return bool(value) and key in value.lower()


def _file_contains(path: Optional[str], key: str) -> bool:
    if not path:
        return False
    paths = []
    if os.path.isdir(path):  # antigravity brain folder
        paths = [os.path.join(path, f) for f in os.listdir(path) if f.endswith(".md")]
    elif os.path.isfile(path):
        paths = [path]
    for p in paths:
        try:
            with open_text(p) as fh:
                if key in fh.read().lower():
                    return True
        except OSError:
            continue
    return False


def find(key: str, reg: Registry, tools: Optional[List[str]] = None, deep: bool = False) -> Result:
    raw = key.strip()
    key = raw.lower().lstrip("@")
    if not key:
        raise ValueError("empty search key")
    tools = tools or list(ADAPTERS)

    hits: Dict[Tuple[str, str], Hit] = {}
    sessions: Dict[Tuple[str, str], Session] = {}
    for t in tools:
        for s in ADAPTERS[t].list_sessions():
            sessions[(t, s.id)] = s
            hits[(t, s.id)] = Hit(t, s.id, s.title, s.cwd, s.updated_at)

    links: Dict[Tuple[str, str], Link] = {(l.tool, l.session_id): l for l in reg.links() if l.tool in tools}
    for k, l in links.items():
        h = hits.get(k)
        if h is None:  # linked but gone from disk (deleted, or another machine)
            h = hits[k] = Hit(l.tool, l.session_id, l.title, l.cwd, None, on_disk=False)
        h.name = l.name
        if l.source_id:
            h.source = f"{l.source_tool} {l.source_id}"

    for k, h in hits.items():
        if _contains(h.session_id, key):
            h.matched.append("id")
        if h.source and _contains(h.source, key):
            h.matched.append("source")
        if _contains(h.title, key):
            h.matched.append("title")
        if _contains(h.cwd, key):
            h.matched.append("cwd")
        if deep and "id" not in h.matched and k in sessions and (
            _file_contains(sessions[k].path, key)
            or (h.tool == "antigravity" and any(key in m.text.lower() for m in antigravity.chat_messages(h.session_id)))
        ):
            h.matched.append("content")

    names = {r["name"]: r["description"] for r in reg.names()}
    matched_names = {n for n, d in names.items() if _contains(n, key) or _contains(d, key)}
    pendings = [p for p in reg.pendings() if p.tool in tools]
    for p in pendings:
        if _contains(p.source_id, key) or _contains(p.handoff, key):
            matched_names.add(p.name)
    for h in hits.values():
        if h.matched and h.name:
            matched_names.add(h.name)

    groups = []
    for n in sorted(matched_names):
        members = sorted((h for h in hits.values() if h.name == n), key=lambda h: (h.tool, h.session_id))
        for h in members:
            if _contains(n, key) and "name" not in h.matched:
                h.matched.insert(0, "name")
        groups.append(NameGroup(n, names.get(n, ""), members, [p for p in pendings if p.name == n], True))

    unnamed = sorted(
        (h for h in hits.values() if h.matched and not h.name),
        key=lambda h: (_rank(h), h.updated_at or ""),
        reverse=True,
    )
    return Result(raw, groups, unnamed)


def _rank(h: Hit) -> int:
    """Id matches first, then sources, titles, paths, content."""
    order = {"id": 5, "source": 4, "title": 3, "cwd": 2, "content": 1}
    return max((order.get(m, 0) for m in h.matched), default=0)
