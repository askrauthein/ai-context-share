from __future__ import annotations

import io
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from ..model import Session


class NotFound(Exception):
    pass


def open_text(path):
    """Open a transcript for reading as text, decompressing .zst (Codex compresses old rollouts)."""
    path = str(path)
    if not path.endswith(".zst"):
        return open(path, encoding="utf-8", errors="replace")
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        zstd = None
    if zstd is not None:
        return io.TextIOWrapper(zstd.open(path, "rb"), encoding="utf-8", errors="replace")
    if shutil.which("zstd"):
        data = subprocess.run(["zstd", "-dc", path], capture_output=True, check=True).stdout
        return io.StringIO(data.decode("utf-8", errors="replace"))
    raise OSError(f"{path} is zstd-compressed: use Python 3.14+ or install the zstd command")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ts_to_iso(value) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        if value > 1e12:  # milliseconds
            value = value / 1000
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def env_path(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or os.path.expanduser(default))


def pick(sessions: Iterable[Session], selector: str, cwd: Optional[str]) -> Session:
    """Resolve ``latest``, a full id, an id prefix or a file path to one session."""
    items: List[Session] = sorted(sessions, key=lambda s: s.updated_at or "", reverse=True)
    if not items:
        raise NotFound("no sessions found")
    if selector in ("latest", "last"):
        if cwd:
            here = [s for s in items if s.cwd and os.path.realpath(s.cwd) == os.path.realpath(cwd)]
            if here:
                return here[0]
        return items[0]
    if os.path.sep in selector and os.path.exists(selector):
        real = os.path.realpath(selector)
        for s in items:
            if s.path and os.path.realpath(s.path) == real:
                return s
    exact = [s for s in items if s.id == selector]
    if exact:
        return exact[0]
    prefix = [s for s in items if s.id.startswith(selector)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise NotFound(f"id prefix {selector!r} is ambiguous ({len(prefix)} sessions)")
    raise NotFound(f"session {selector!r} not found")
