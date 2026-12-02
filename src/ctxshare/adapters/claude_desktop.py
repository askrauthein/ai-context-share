"""Claude desktop app (Code tab): make imported Claude Code sessions show up in its sidebar.

The desktop app keeps its own list of Code sessions, one JSON file per session:

    ~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<uuid>.json

Each file points at a Claude Code transcript through ``cliSessionId`` and carries
the workspace (``cwd``), which is the project the sidebar groups it under. A
transcript written to ``~/.claude/projects`` alone is resumable from the CLI but
is not listed by the app, so the import writes this file as well.

Only the fields the app needs to list and resume a session are written; the app
fills in the rest the first time the session is opened. Deleted sessions leave a
``deleted_<uuid>`` marker, which this module never touches.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Dict, Optional


def root() -> Path:
    base = os.environ.get("CTXSHARE_CLAUDE_DESKTOP_DIR") or "~/Library/Application Support/Claude"
    return Path(os.path.expanduser(base))


def sessions_dir() -> Optional[Path]:
    """The <account>/<org> folder of the signed-in account, or None if the app never stored a Code session."""
    base = root() / "claude-code-sessions"
    if not base.is_dir():
        return None
    account = None
    try:
        account = json.loads((root() / "config.json").read_text()).get("lastKnownAccountUuid")
    except (OSError, ValueError):
        pass
    accounts = [base / account] if account and (base / account).is_dir() else [p for p in base.iterdir() if p.is_dir()]
    orgs = [o for a in accounts for o in a.iterdir() if o.is_dir()]
    if not orgs:
        return None
    return max(orgs, key=lambda p: p.stat().st_mtime)


def registered() -> Dict[str, Path]:
    """cliSessionId -> desktop session file, for sessions the app lists."""
    d = sessions_dir()
    out: Dict[str, Path] = {}
    if d is None:
        return out
    for path in d.glob("local_*.json"):
        try:
            cli_id = json.loads(path.read_text()).get("cliSessionId")
        except (OSError, ValueError):
            continue
        if cli_id:
            out[cli_id] = path
    return out


def register(cli_session_id: str, cwd: str, title: str, model: Optional[str] = None) -> Optional[Dict[str, str]]:
    """List a Claude Code transcript in the desktop app's sidebar; returns None if the app is not set up."""
    d = sessions_dir()
    if d is None:
        return None
    existing = registered().get(cli_session_id)
    if existing:
        return {"id": existing.stem, "path": str(existing)}
    now = int(time.time() * 1000)
    local_id = f"local_{uuid.uuid4()}"
    record = {
        "sessionId": local_id,
        "cliSessionId": cli_session_id,
        "cwd": cwd,
        "originCwd": cwd,
        "createdAt": now,
        "lastActivityAt": now,
        "isArchived": False,
        "title": title,
        "titleSource": "user",
        "permissionMode": "default",
        "completedTurns": 0,
    }
    if model:
        record["model"] = model
    path = d / f"{local_id}.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return {"id": local_id, "path": str(path)}
