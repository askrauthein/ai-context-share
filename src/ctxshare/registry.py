"""Registry of shared names: one name, the matching session in each tool.

    my-project -> claude      b27f4e90-91c5-...
                  -> codex       0193a7e2-1c4f-...
                  -> antigravity 8e5b1d72-6a3f-...

Stored in ~/.ctxshare/registry.sqlite (override with CTXSHARE_HOME). A session
belongs to at most one name; a name may hold several sessions of the same tool,
the most recently linked one is what ``@name`` resolves to.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from .adapters.base import NotFound, now_iso

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS names (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
    tool        TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    name        TEXT NOT NULL REFERENCES names(name) ON DELETE CASCADE ON UPDATE CASCADE,
    title       TEXT NOT NULL DEFAULT '',
    cwd         TEXT,
    origin      TEXT NOT NULL DEFAULT 'manual',  -- manual | import
    source_tool TEXT,                            -- for imports: where it came from
    source_id   TEXT,
    linked_at   TEXT NOT NULL,
    PRIMARY KEY (tool, session_id)
);
CREATE INDEX IF NOT EXISTS links_by_name ON links(name, tool, linked_at);
-- An import whose target session does not exist yet (Antigravity, --handoff):
-- the session appears only when the user opens the tool and sends the prompt.
CREATE TABLE IF NOT EXISTS pending (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL REFERENCES names(name) ON DELETE CASCADE ON UPDATE CASCADE,
    tool        TEXT NOT NULL,
    cwd         TEXT NOT NULL,
    handoff     TEXT NOT NULL,   -- path of the handoff file the new session will read
    source_tool TEXT,
    source_id   TEXT,
    known_ids   TEXT NOT NULL DEFAULT '[]',  -- JSON: the tool's session ids at handoff time
    created_at  TEXT NOT NULL,
    created_ts  REAL NOT NULL
);
"""


@dataclass
class Pending:
    id: int
    name: str
    tool: str
    cwd: str
    handoff: str
    source_tool: Optional[str]
    source_id: Optional[str]
    known_ids: str
    created_at: str
    created_ts: float


@dataclass
class Link:
    name: str
    tool: str
    session_id: str
    title: str
    cwd: Optional[str]
    origin: str
    source_tool: Optional[str]
    source_id: Optional[str]
    linked_at: str


def default_path() -> Path:
    home = os.environ.get("CTXSHARE_HOME") or os.path.expanduser("~/.ctxshare")
    return Path(home) / "registry.sqlite"


def valid_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise ValueError(
            f"invalid name {name!r}: use letters, digits, '.', '_' or '-' (max 64), starting with a letter or digit"
        )
    return name


class Registry:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path or default_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists()
        self.con = sqlite3.connect(str(self.path), timeout=5)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.executescript(SCHEMA)
        if fresh:
            os.chmod(self.path, 0o600)

    def close(self) -> None:
        self.con.close()

    # names -----------------------------------------------------------------

    def add_name(self, name: str, description: str = "", exist_ok: bool = False) -> bool:
        valid_name(name)
        with self.con:
            cur = self.con.execute(
                "INSERT OR IGNORE INTO names (name, description, created_at) VALUES (?, ?, ?)",
                (name, description, now_iso()),
            )
        if cur.rowcount == 0 and not exist_ok:
            raise ValueError(f"name {name!r} already exists")
        return cur.rowcount == 1

    def has_name(self, name: str) -> bool:
        return self.con.execute("SELECT 1 FROM names WHERE name = ?", (name,)).fetchone() is not None

    def names(self) -> List[sqlite3.Row]:
        return list(
            self.con.execute(
                """SELECT n.name, n.description, n.created_at,
                          group_concat(DISTINCT l.tool) AS tools, count(l.session_id) AS sessions
                   FROM names n LEFT JOIN links l ON l.name = n.name
                   GROUP BY n.name ORDER BY n.name"""
            )
        )

    def rename(self, old: str, new: str) -> None:
        valid_name(new)
        with self.con:
            cur = self.con.execute("UPDATE names SET name = ? WHERE name = ?", (new, old))
        if cur.rowcount == 0:
            raise NotFound(f"name {old!r} not found")

    def remove_name(self, name: str) -> int:
        """Delete a name and its links (sessions themselves are untouched)."""
        with self.con:
            n = self.con.execute("SELECT count(*) FROM links WHERE name = ?", (name,)).fetchone()[0]
            cur = self.con.execute("DELETE FROM names WHERE name = ?", (name,))
        if cur.rowcount == 0:
            raise NotFound(f"name {name!r} not found")
        return n

    # links -----------------------------------------------------------------

    def link(
        self,
        name: str,
        tool: str,
        session_id: str,
        title: str = "",
        cwd: Optional[str] = None,
        origin: str = "manual",
        source_tool: Optional[str] = None,
        source_id: Optional[str] = None,
        create: bool = True,
    ) -> Optional[str]:
        """Link a session to ``name``; returns the name it was linked to before, if different."""
        valid_name(name)
        if not self.has_name(name):
            if not create:
                raise NotFound(f"name {name!r} not found (create it with: ctxshare name add {name})")
            self.add_name(name)
        prev = self.name_of(tool, session_id)
        with self.con:
            self.con.execute(
                """INSERT INTO links (tool, session_id, name, title, cwd, origin, source_tool, source_id, linked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (tool, session_id) DO UPDATE SET
                     name = excluded.name, title = excluded.title, cwd = excluded.cwd,
                     origin = excluded.origin, source_tool = excluded.source_tool,
                     source_id = excluded.source_id, linked_at = excluded.linked_at""",
                (tool, session_id, name, title, cwd, origin, source_tool, source_id, now_iso()),
            )
        return prev if prev and prev != name else None

    def unlink(self, tool: str, session_id: str) -> str:
        name = self.name_of(tool, session_id)
        if not name:
            raise NotFound(f"{tool} session {session_id} is not linked to any name")
        with self.con:
            self.con.execute("DELETE FROM links WHERE tool = ? AND session_id = ?", (tool, session_id))
        return name

    def name_of(self, tool: str, session_id: str) -> Optional[str]:
        row = self.con.execute(
            "SELECT name FROM links WHERE tool = ? AND session_id = ?", (tool, session_id)
        ).fetchone()
        return row["name"] if row else None

    def links(self, name: Optional[str] = None, tool: Optional[str] = None) -> List[Link]:
        sql = "SELECT * FROM links WHERE 1=1"
        args: list = []
        if name:
            sql += " AND name = ?"
            args.append(name)
        if tool:
            sql += " AND tool = ?"
            args.append(tool)
        sql += " ORDER BY name, tool, linked_at DESC, rowid DESC"
        return [Link(**{k: r[k] for k in r.keys()}) for r in self.con.execute(sql, args)]

    def resolve(self, name: str, tool: str) -> Link:
        """The session of ``tool`` that ``name`` points at (the most recently linked)."""
        if not self.has_name(name):
            raise NotFound(f"name {name!r} not found")
        found = self.links(name, tool)
        if not found:
            have = sorted({l.tool for l in self.links(name)})
            raise NotFound(
                f"name {name!r} has no {tool} session" + (f" (it has: {', '.join(have)})" if have else "")
            )
        return found[0]

    # pending ---------------------------------------------------------------

    def add_pending(
        self,
        name: str,
        tool: str,
        cwd: str,
        handoff: str,
        known_ids: List[str],
        source_tool: Optional[str] = None,
        source_id: Optional[str] = None,
    ) -> int:
        valid_name(name)
        if not self.has_name(name):
            self.add_name(name)
        with self.con:
            cur = self.con.execute(
                """INSERT INTO pending (name, tool, cwd, handoff, source_tool, source_id, known_ids, created_at, created_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, tool, cwd, handoff, source_tool, source_id, json.dumps(sorted(known_ids)), now_iso(), time.time()),
            )
        return cur.lastrowid

    def pendings(self, name: Optional[str] = None) -> List[Pending]:
        sql, args = "SELECT * FROM pending", []
        if name:
            sql += " WHERE name = ?"
            args.append(name)
        return [Pending(**{k: r[k] for k in r.keys()}) for r in self.con.execute(sql + " ORDER BY id", args)]

    def resolve_pending(self, pending: Pending, session_id: str, title: str = "", cwd: Optional[str] = None) -> None:
        with self.con:
            self.con.execute("DELETE FROM pending WHERE id = ?", (pending.id,))
        self.link(
            pending.name, pending.tool, session_id, title, cwd or pending.cwd,
            origin="import", source_tool=pending.source_tool, source_id=pending.source_id,
        )

    def drop_pending(self, pending_id: int) -> None:
        with self.con:
            self.con.execute("DELETE FROM pending WHERE id = ?", (pending_id,))

    def all_session_names(self) -> dict:
        return {(r["tool"], r["session_id"]): r["name"] for r in self.con.execute("SELECT tool, session_id, name FROM links")}
