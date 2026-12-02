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
import subprocess
import time
import uuid
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from ..model import Artifact, Context, Session
from ..render import Budget, to_markdown
from .base import pick, ts_to_iso

NAME = "antigravity"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MANAGER_APP = "Antigravity"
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
