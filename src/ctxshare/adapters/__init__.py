from . import antigravity, claude, codex

ADAPTERS = {
    "claude": claude,
    "codex": codex,
    "antigravity": antigravity,
}

ALIASES = {
    "claude": "claude",
    "claude-code": "claude",
    "cc": "claude",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "ag": "antigravity",
    # Both surfaces use the same on-disk conversation format.  The CLI keeps
    # the spelling of this alias separately when deciding which app to open.
    "antigravity-ide": "antigravity",
    "agy-ide": "antigravity",
}


def resolve(name: str) -> str:
    key = ALIASES.get(name.lower())
    if not key:
        raise ValueError(f"unknown tool {name!r}; use one of: claude, codex, antigravity")
    return key
