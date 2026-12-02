"""Antigravity: ~/.gemini/antigravity

* conversations/<id>.pb   - the conversation itself; encrypted at rest, not readable.
* brain/<id>/*.md         - the agent's artifacts (task.md, implementation_plan.md,
                            walkthrough.md, ...) with <name>.metadata.json beside them.
* agyhub_summaries_proto.pb - plain protobuf with each conversation's title and
                            workspace URI.
* conversation_summaries.db - SQLite kept by the Manager: one row per
                            conversation with its visual project (project_id),
                            and a full-text index (conversations_fts) whose
                            user_body/agent_body columns hold the plain text of
                            every prompt and reply, with per-step byte offsets.

Export carries the title, workspace, visual project, the text of the chat
(prompts and replies, read from the search index; tool calls are not indexed)
and the artifacts.  Import cannot write an encrypted conversation, so it writes
a handoff file into the workspace and prints the prompt that makes the agent
read it.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from ..model import Artifact, Context, Message, Session
from ..render import Budget, to_markdown
from .base import pick, ts_to_iso

NAME = "antigravity"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MANAGER_APP = "Antigravity"
NO_PROJECT = "outside-of-project"
IDE_CLI = Path("/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide")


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


# --- conversation_summaries.db (Manager's index) -----------------------------


def _db() -> Optional[sqlite3.Connection]:
    path = root() / "conversation_summaries.db"
    if not path.is_file():
        return None
    con = None
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        con.execute("SELECT 1 FROM conversation_summaries LIMIT 1")
        return con
    except sqlite3.Error:
        if con is not None:
            con.close()
        return None


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _workspace(uris: str) -> Optional[str]:
    try:
        items = json.loads(uris or "[]")
    except ValueError:
        return None
    for uri in items:
        if isinstance(uri, str) and uri.startswith("file://"):
            return unquote(urlparse(uri).path)
    return None


def _db_time(value: str) -> Optional[str]:
    """'2026-12-02 22:39:40.560308+00:00' -> '2026-12-02T22:39:40Z'."""
    value = _text(value)
    if len(value) < 19:
        return None
    return value[:10] + "T" + value[11:19] + "Z"


def _index() -> Dict[str, dict]:
    """conversation id -> title, workspace, project id/name, updated_at, parent."""
    con = _db()
    if con is None:
        return {}
    out: Dict[str, dict] = {}
    try:
        for cid, title, uris, mtime, project_id, parent in con.execute(
            "SELECT conversation_id, title, workspace_uris, last_modified_time, project_id, "
            "parent_conversation_id FROM conversation_summaries"
        ):
            out[cid] = {
                "title": _text(title),
                "cwd": _workspace(_text(uris)),
                "updated_at": _db_time(mtime),
                "project_id": _text(project_id) or None,
                "project": None,
                "parent": _text(parent) or None,
            }
        try:
            rows = con.execute(
                "SELECT c0, c10, c11, c12 FROM conversations_fts_content WHERE c1 = -1"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for cid, title, _workspace_name, project in rows:
            row = out.get(cid)
            if row is None:
                continue
            row["title"] = row["title"] or _text(title)
            row["project"] = _text(project) or None
    except sqlite3.Error:
        return out
    finally:
        con.close()
    return out


def _segments(body: str, offsets) -> List[Tuple[int, str]]:
    """Split one indexed body into (step, text) using its [[step, byte offset], ...] list."""
    try:
        marks = [(int(step), int(start)) for step, start in json.loads(_text(offsets) or "[]")]
    except (ValueError, TypeError):
        return []
    raw = _text(body).encode("utf-8")
    out = []
    for i, (step, start) in enumerate(marks):
        end = marks[i + 1][1] if i + 1 < len(marks) else len(raw)
        text = raw[start:end].decode("utf-8", errors="replace").strip()
        if text:
            out.append((step, text))
    return out


def chat_messages(cid: str) -> List[Message]:
    """The prompts and replies of a conversation, in step order, from the search index."""
    con = _db()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT c13, c14, c8, c9 FROM conversations_fts_content "
            "WHERE c0 = ? AND c1 >= 0 ORDER BY c1",
            (cid,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    steps: List[Tuple[int, int, str, str]] = []
    for user_body, agent_body, user_offsets, agent_offsets in rows:
        steps += [(step, 0, "user", text) for step, text in _segments(user_body, user_offsets)]
        steps += [(step, 1, "assistant", text) for step, text in _segments(agent_body, agent_offsets)]
    steps.sort()
    messages: List[Message] = []
    for _step, _order, role, text in steps:
        if messages and messages[-1].role == role:
            messages[-1].text += "\n\n" + text
        else:
            messages.append(Message(role, text))
    return messages


# --- listing and export ------------------------------------------------------


def _artifact_files(conv_dir: Path) -> Iterator[Path]:
    for p in sorted(conv_dir.glob("*")):
        if p.is_file() and p.suffix in (".md", ".txt") and ".resolved" not in p.name:
            yield p


def list_sessions(include_subagents: bool = False) -> List[Session]:
    summaries = _summaries()
    index = _index()
    ids = set(summaries) | set(index)
    for sub in ("conversations", "brain"):
        d = root() / sub
        if d.is_dir():
            ids.update(p.stem if p.is_file() else p.name for p in d.iterdir() if UUID.match(p.stem))
    out = []
    for cid in ids:
        title, workspace = summaries.get(cid, ("", None))
        row = index.get(cid, {})
        if row.get("parent") and not include_subagents:
            continue
        title = title or row.get("title") or ""
        workspace = workspace or row.get("cwd")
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
        if row.get("updated_at"):
            stamps.append(row["updated_at"])
        project_id = row.get("project_id")
        out.append(
            Session(
                NAME,
                cid,
                (title or "(untitled)")[:120],
                workspace,
                max(stamps) if stamps else (ts_to_iso(max(mtimes)) if mtimes else None),
                str(brain) if brain.is_dir() else None,
                project_id=project_id if project_id != NO_PROJECT else None,
                project=row.get("project") if project_id != NO_PROJECT else None,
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
        project=session.project,
    )
    ctx.messages = chat_messages(session.id)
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
    if ctx.messages:
        ctx.notes.append(
            "Antigravity stores the conversation encrypted; the prompts and replies here come from its "
            "search index, which keeps their text but not the agent's tool calls or their output."
        )
    else:
        ctx.notes.append(
            "Antigravity stores the chat itself encrypted; this export holds the conversation's "
            "title, workspace and the agent's artifacts (task list, plan, walkthrough), not the chat turns."
        )
    if not ctx.artifacts and not ctx.messages:
        ctx.notes.append("This conversation has no artifacts on disk, so only its title and workspace were exported.")
    return ctx


# --- visual projects (Manager) ----------------------------------------------


def _uri_path(uri: Optional[str]) -> Optional[str]:
    return unquote(urlparse(uri).path) if uri and uri.startswith("file://") else None


def list_projects(api: bool = True) -> List[dict]:
    """Visual projects: id, name, folder and their (top-level) conversations, newest first.

    Names and folders come from the running Manager's API when it is up; otherwise
    from the index, which records each conversation's project id, project name and
    workspace.
    """
    sessions = [s for s in list_sessions() if s.project_id]
    projects: Dict[str, dict] = {}
    if api:
        try:
            connection = _manager_connection(start=False)
            ids = [i for i in _rpc("ListProjects", {}, connection).get("projectIds", []) if i != NO_PROJECT]
            if ids:
                for project in _rpc("ReadProjects", {"ids": ids}, connection).get("projects", []):
                    projects[project["id"]] = {
                        "id": project["id"],
                        "name": project.get("name") or "",
                        "folder": _uri_path(_resource_uri(project)),
                        "sessions": [],
                    }
        except (RuntimeError, ValueError, KeyError, OSError):
            pass
    for s in sorted(sessions, key=lambda s: s.updated_at or "", reverse=True):
        project = projects.setdefault(
            s.project_id, {"id": s.project_id, "name": s.project or "", "folder": None, "sessions": []}
        )
        project["name"] = project["name"] or s.project or ""
        project["folder"] = project["folder"] or s.cwd
        project["sessions"].append(s)
    return sorted(
        projects.values(),
        key=lambda p: (p["sessions"][0].updated_at or "") if p["sessions"] else "",
        reverse=True,
    )


def find_project(selector: str, api: bool = True) -> dict:
    """A visual project by id, id prefix, name or folder path."""
    from .base import NotFound

    if not selector:
        raise NotFound("give a project name, id or folder (see: ctxshare projects)")
    projects = list_projects(api)
    real = os.path.realpath(selector) if os.path.exists(selector) else None
    for test in (
        lambda p: p["id"] == selector,
        lambda p: p["name"] == selector,
        lambda p: real is not None and p["folder"] and os.path.realpath(p["folder"]) == real,
        lambda p: p["name"].lower() == selector.lower(),
        lambda p: p["id"].startswith(selector),
    ):
        hits = [p for p in projects if test(p)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise NotFound(f"project {selector!r} is ambiguous: " + ", ".join(f"{p['name']} ({p['id'][:8]})" for p in hits))
    raise NotFound(f"Antigravity project {selector!r} not found (see: ctxshare projects)")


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


# --- launching the two Antigravity surfaces --------------------------------


def _daemon_file() -> Optional[Path]:
    daemon = root() / "daemon"
    files = sorted(daemon.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if daemon.is_dir() else []
    for path in files:
        try:
            data = json.loads(path.read_text())
            os.kill(int(data["pid"]), 0)
            if data.get("httpPort") and data.get("csrfToken"):
                return path
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _manager_connection(start: bool = True, timeout: float = 12.0) -> dict:
    """Return the running Manager's loopback endpoint, starting it on macOS."""
    path = _daemon_file()
    if path is None and start:
        subprocess.run(["open", "-a", MANAGER_APP], check=False)
        deadline = time.monotonic() + timeout
        while path is None and time.monotonic() < deadline:
            time.sleep(0.1)
            path = _daemon_file()
    if path is None:
        raise RuntimeError("Antigravity Manager is not running (or its local API was not found)")
    return json.loads(path.read_text())


def _rpc(method: str, body: dict, connection: Optional[dict] = None) -> dict:
    connection = connection or _manager_connection()
    url = (
        f"http://127.0.0.1:{int(connection['httpPort'])}/"
        f"exa.language_server_pb.LanguageServerService/{method}"
    )
    req = Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": connection["csrfToken"],
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as response:
            raw = response.read()
    except (OSError, URLError) as exc:
        raise RuntimeError(f"Antigravity Manager API failed: {exc}") from exc
    return json.loads(raw or b"{}")


def _resource_uri(project: dict) -> Optional[str]:
    for resource in project.get("projectResources", {}).get("resources", []):
        uri = resource.get("folderUri")
        if uri:
            return uri
        git = resource.get("gitFolder")
        if isinstance(git, dict) and git.get("folderUri"):
            return git["folderUri"]
    return None


def ensure_manager_project(cwd: str) -> str:
    """Return the Manager project for cwd, creating the visual container."""
    connection = _manager_connection()
    wanted = Path(cwd).resolve().as_uri()
    ids = _rpc("ListProjects", {}, connection).get("projectIds", [])
    ids = [project_id for project_id in ids if project_id != "outside-of-project"]
    if ids:
        projects = _rpc("ReadProjects", {"ids": ids}, connection).get("projects", [])
        for project in projects:
            uri = _resource_uri(project)
            if uri and Path(unquote(urlparse(uri).path)).resolve() == Path(cwd).resolve():
                return project["id"]

    project_id = str(uuid.uuid4())
    project = {
        "id": project_id,
        "name": Path(cwd).resolve().name or "workspace",
        "projectResources": {"resources": [{"folderUri": wanted}]},
        "settings": {},
    }
    _rpc("CreateProject", {"project": project}, connection)
    return project_id


def manager_deep_link(project_id: str, prompt: Optional[str] = None) -> str:
    query = {"project": project_id}
    if prompt:
        query["prompt"] = prompt
    return "antigravity://open?" + urlencode(query)


def open_manager(cwd: str, prompt: Optional[str] = None) -> Tuple[List[str], str]:
    project_id = ensure_manager_project(cwd)
    link = manager_deep_link(project_id, prompt)
    return ["open", link], project_id


def submit_manager_prompt(delay: float = 0.8) -> bool:
    """Submit the prompt populated by the deep link in the Manager window."""
    script = (
        f"delay {delay}\n"
        'tell application "Antigravity" to activate\n'
        'tell application "System Events"\n'
        '  tell process "Antigravity" to key code 36\n'
        "end tell\n"
    )
    return subprocess.run(
        ["osascript", "-e", script], check=False, capture_output=True,
    ).returncode == 0


def ide_command(cwd: str) -> List[str]:
    binary = str(IDE_CLI) if IDE_CLI.exists() else "antigravity-ide"
    return [binary, "--new-window", cwd]
