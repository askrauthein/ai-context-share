"""Tool-neutral representation of an AI coding session ("context bundle")."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

SCHEMA = "ctxshare/v1"

# Message kinds:
#   text         - prose written by the user or the assistant
#   tool_call    - the assistant invoked a tool (tool_name + text holds the input)
#   tool_result  - output returned by a tool
#   summary      - a compaction summary produced by the source tool
KINDS = ("text", "tool_call", "tool_result", "summary")
ROLES = ("user", "assistant")


@dataclass
class Message:
    role: str
    text: str
    kind: str = "text"
    tool_name: Optional[str] = None
    timestamp: Optional[str] = None


@dataclass
class Artifact:
    name: str
    content: str
    kind: Optional[str] = None
    summary: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class Session:
    """Lightweight listing entry, cheap to build without parsing a whole transcript."""

    tool: str
    id: str
    title: str
    cwd: Optional[str]
    updated_at: Optional[str]
    path: Optional[str] = None
    project_id: Optional[str] = None  # Antigravity visual project
    project: Optional[str] = None  # its name


@dataclass
class Context:
    source_tool: str
    source_id: str
    title: str = ""
    cwd: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    model: Optional[str] = None
    messages: List[Message] = field(default_factory=list)
    artifacts: List[Artifact] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    name: Optional[str] = None  # shared name from the ctxshare registry, if any
    project: Optional[str] = None  # visual project in the source tool (Antigravity), if any
    schema: str = SCHEMA

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Context":
        if data.get("schema") != SCHEMA:
            raise ValueError(f"unsupported bundle schema: {data.get('schema')!r} (expected {SCHEMA})")
        data = dict(data)
        data["messages"] = [Message(**m) for m in data.get("messages", [])]
        data["artifacts"] = [Artifact(**a) for a in data.get("artifacts", [])]
        return cls(**data)

    @classmethod
    def from_json(cls, text: str) -> "Context":
        return cls.from_dict(json.loads(text))

    def strip_reimport(self) -> "Context":
        """Drop headers that ctxshare itself added when this session was imported.

        Without this, a session moved Codex -> Claude -> Codex would stack one
        preamble and one "[tool]" title prefix per hop.
        """
        while self.title.startswith("[") and "] " in self.title[:16]:
            self.title = self.title.split("] ", 1)[1]
        for m in self.messages:
            if m.role == "user" and m.kind == "text":
                while m.text.startswith("[ctxshare]") and "\n\n---\n\n" in m.text:
                    m.text = m.text.split("\n\n---\n\n", 1)[1]
                break
        return self

    def user_prompts(self) -> List[Message]:
        return [m for m in self.messages if m.role == "user" and m.kind == "text"]
