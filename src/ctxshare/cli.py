"""ctxshare - move session context between Claude Code, Codex and Antigravity."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import List, Optional

from . import __version__
from .adapters import ADAPTERS, antigravity, claude_desktop, resolve
from .adapters.base import NotFound, pick
from .model import Context, Session
from .registry import NAME_RE, Link, Registry
from .find import find as find_contexts
from .sync import known_ids, sync as sync_pending
from .render import Budget, TOOL_NAMES, to_markdown


def _budget(args) -> Budget:
    return Budget(max_chars=args.max_chars, tool_chars=args.tool_chars, tools=args.tools)


def _add_budget(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("context budget")
    g.add_argument("--max-chars", type=int, default=150_000, help="cap for the whole transcript (0 = no cap)")
    g.add_argument("--tool-chars", type=int, default=1_500, help="cap for each tool call/output in summary mode")
    g.add_argument(
        "--tools",
        choices=("summary", "full", "none"),
        default="summary",
        help="how to carry tool calls and their output (default: summary, i.e. shortened)",
    )


def _registry(sync: Optional[str] = None) -> Registry:
    """Open the registry; with ``sync`` (a name, or "" for all) resolve pending links first."""
    reg = Registry()
    if sync is not None and reg.pendings(sync or None):
        for o in sync_pending(reg, sync or None):
            if o.status == "linked" and o.candidates:
                s = o.candidates[0]
                print(f"ctxshare: linked {s.tool} {s.id} to {o.pending.name} ({s.title})", file=sys.stderr)
    return reg


def _name_selector(selector: str) -> Optional[str]:
    """'@name' always means a registry name; a bare word does when it is a registered name."""
    if selector.startswith("@"):
        return selector[1:]
    if selector in ("latest", "last") or os.path.sep in selector:
        return None
    reg = _registry()
    try:
        return selector if reg.has_name(selector) else None
    finally:
        reg.close()


def _session_id(tool: str, selector: str) -> str:
    """Turn a SESSION argument into something the adapter understands."""
    name = _name_selector(selector)
    if not name:
        return selector
    reg = _registry(sync=name)
    try:
        return reg.resolve(name, tool).session_id
    finally:
        reg.close()


def _load(tool: str, selector: str) -> Context:
    tool = resolve(tool)
    ctx = ADAPTERS[tool].load(_session_id(tool, selector), cwd=os.getcwd()).strip_reimport()
    reg = _registry()
    try:
        ctx.name = reg.name_of(tool, ctx.source_id) or ctx.name
    finally:
        reg.close()
    return ctx


def cmd_list(args) -> int:
    tools = [resolve(t) for t in args.tool] if args.tool else list(ADAPTERS)
    sessions = []
    for t in tools:
        sessions.extend(ADAPTERS[t].list_sessions())
    if args.here:
        here = os.path.realpath(os.getcwd())
        sessions = [s for s in sessions if s.cwd and os.path.realpath(s.cwd) == here]
    sessions.sort(key=lambda s: s.updated_at or "", reverse=True)
    sessions = sessions[: args.limit] if args.limit else sessions
    if args.json:
        print(json.dumps([asdict(s) for s in sessions], ensure_ascii=False, indent=2))
        return 0
    if not sessions:
        print("no sessions found", file=sys.stderr)
        return 1
    reg = _registry(sync="")
    names = reg.all_session_names()
    reg.close()
    width = shutil.get_terminal_size((140, 20)).columns
    home = os.path.expanduser("~")
    for s in sessions:
        cwd = (s.cwd or "-").replace(home, "~", 1)
        name = names.get((s.tool, s.id), "")
        line = f"{s.tool:<11} {s.id[:8]}  {(s.updated_at or '')[:16]:<16}  {name[:18]:<18}  {cwd[-36:]:<36}  {s.title}"
        print(line[:width])
    return 0


def cmd_show(args) -> int:
    ctx = _load(args.tool, args.session)
    sys.stdout.write(to_markdown(ctx, _budget(args)))
    return 0


def cmd_export(args) -> int:
    ctx = _load(args.tool, args.session)
    fmt = args.format or ("md" if args.output and args.output.endswith(".md") else "json")
    body = ctx.to_json() + "\n" if fmt == "json" else to_markdown(ctx, _budget(args))
    if args.output == "-":
        sys.stdout.write(body)
        return 0
    out = Path(args.output or f"{ctx.source_tool}-{ctx.source_id[:8]}.{'ctx.json' if fmt == 'json' else 'md'}")
    out.write_text(body, encoding="utf-8")
    os.chmod(out, 0o600)
    print(
        f"exported {TOOL_NAMES[ctx.source_tool]} session {ctx.source_id} "
        f"({len(ctx.messages)} messages, {len(ctx.artifacts)} artifacts) -> {out}"
    )
    return 0


def _target_cwd(ctx: Context, explicit: Optional[str]) -> str:
    if explicit:
        return os.path.realpath(explicit)
    if ctx.cwd and os.path.isdir(ctx.cwd):
        return ctx.cwd
    return os.getcwd()


def _copy(text: str) -> bool:
    if not shutil.which("pbcopy"):
        return False
    subprocess.run(["pbcopy"], input=text.encode(), check=False)
    return True


def _import(ctx: Context, args) -> int:
    return 0 if _do_import(ctx, args) is not None else 2


def _do_import(ctx: Context, args) -> Optional[dict]:
    """Write ctx into args.to; returns the writer's result (None on error, {} on dry run)."""
    target = resolve(args.to)
    surface = "antigravity-ide" if args.to.lower() in ("antigravity-ide", "agy-ide") else target
    cwd = _target_cwd(ctx, args.cwd)
    budget = _budget(args)
    if not os.path.isdir(cwd):
        print(f"target directory does not exist: {cwd}", file=sys.stderr)
        return None
    if args.dry_run:
        sys.stdout.write(to_markdown(ctx, budget, target))
        return {}
    if args.handoff or target == "antigravity":
        res = antigravity.write_handoff(ctx, cwd, budget, target)
    elif target == "codex":
        res = ADAPTERS[target].write(ctx, cwd, budget, index=not args.no_index)
    else:
        res = ADAPTERS[target].write(ctx, cwd, budget)

    src = TOOL_NAMES.get(ctx.source_tool, ctx.source_tool)
    print(f"imported {src} session {ctx.source_id} into {TOOL_NAMES[target]}")
    print(f"  workspace: {cwd}")
    print(f"  written:   {res['path']}")
    if res.get("index"):
        print(f"  index:     {res['index']}")
    if target == "claude" and res.get("native") and not getattr(args, "no_desktop", False):
        desk = claude_desktop.register(res["id"], cwd, f"[{ctx.source_tool}] {ctx.title or ctx.source_id}"[:120])
        if desk:
            res["desktop"] = desk["id"]
            print(f"  desktop:   listed in the Claude app (Code) under {cwd}")

    name = args.name or ctx.name
    if name:
        reg = _registry()
        try:
            # The source joins the name too, so both sides answer to it.
            if ctx.source_tool in ADAPTERS and not reg.name_of(ctx.source_tool, ctx.source_id):
                reg.link(name, ctx.source_tool, ctx.source_id, ctx.title, ctx.cwd)
            if res.get("native"):
                reg.link(
                    name, target, res["id"], ctx.title, cwd,
                    origin="import", source_tool=ctx.source_tool, source_id=ctx.source_id,
                )
                print(f"  name:      {name} -> {target} {res['id']}")
            else:
                reg.add_pending(
                    name, target, cwd, res["path"], known_ids(target),
                    source_tool=ctx.source_tool, source_id=ctx.source_id,
                )
                print(
                    f"  name:      {name} -> {target} pending: the conversation that reads this handoff "
                    f"is linked automatically (see: ctxshare name show {name})"
                )
        finally:
            reg.close()
    follow = res.get("resume") or res.get("prompt")
    if res.get("resume"):
        print(f"\nresume with:\n  {res['resume']}")
    else:
        print(f"\nopen the workspace in {TOOL_NAMES[target]} and send:\n  {res['prompt']}")
    if args.copy and follow and _copy(follow):
        print("(copied to clipboard)")
    res.update(target=target, surface=surface, cwd=cwd, title=ctx.title)
    return res


def cmd_import(args) -> int:
    text = sys.stdin.read() if args.bundle == "-" else Path(args.bundle).read_text(encoding="utf-8")
    return _import(Context.from_json(text), args)


def _project_name(name: str) -> Optional[str]:
    """A shared name made from a project name ('swarm/board' -> 'swarm-board'), or None."""
    slug = "".join(c if c.isalnum() or c in "._-" else "-" for c in name).strip("-._")[:64]
    return slug if slug and NAME_RE.match(slug) else None


def _imported_from_antigravity(target: str) -> dict:
    """Antigravity conversation id -> the link of its import into ``target`` that still exists on disk."""
    on_disk = {s.id for s in ADAPTERS[target].list_sessions()}
    reg = _registry()
    try:
        links = reg.links(tool=target)
    finally:
        reg.close()
    return {
        l.source_id: l for l in links
        if l.origin == "import" and l.source_tool == "antigravity" and l.session_id in on_disk
    }


def cmd_transfer_project(args) -> int:
    """Import every conversation of an Antigravity visual project."""
    if resolve(args.source) != "antigravity":
        raise ValueError("--project works with Antigravity visual projects: ctxshare transfer agy --project NAME --to TOOL")
    target = resolve(args.to)
    if target == "antigravity":
        raise ValueError("--project imports into claude or codex")
    project = antigravity.find_project(args.project)
    sessions = project["sessions"]
    cwd = os.path.realpath(args.cwd) if args.cwd else project["folder"]
    if not cwd or not os.path.isdir(cwd):
        raise NotFound(
            f"project {project['name']} has no folder on this machine ({cwd or 'none'}); pass --cwd DIR"
        )
    if not sessions:
        raise NotFound(f"project {project['name']} has no conversations")
    if not args.name:
        args.name = _project_name(project["name"])
    args.cwd = cwd
    print(f"Antigravity project {project['name']} ({project['id']}): {len(sessions)} conversations -> "
          f"{TOOL_NAMES[target]} in {cwd}\n")
    imported = skipped = 0
    previous = {} if args.dry_run else _imported_from_antigravity(target)
    for s in reversed(sessions):  # oldest first, so the newest ends up on top of the sidebar
        done = previous.get(s.id)
        if done:
            print(f"skip {s.id[:8]}  {s.title}: already imported as {target} {done.session_id}")
            if target == "claude" and not args.no_desktop and not args.dry_run:
                desk = claude_desktop.register(done.session_id, done.cwd or cwd, f"[antigravity] {s.title}"[:120])
                if desk:
                    print(f"     desktop: listed in the Claude app (Code)")
            skipped += 1
            continue
        ctx = _load("antigravity", s.id)
        if _do_import(ctx, args) is None:
            return 2
        imported += 1
        print()
    print(f"{imported} imported, {skipped} already there")
    if args.name and not args.dry_run:
        print(f"see them all with: ctxshare name show {args.name}")
    return 0


def cmd_projects(args) -> int:
    projects = antigravity.list_projects()
    if args.json:
        print(json.dumps(
            [{**p, "sessions": [asdict(s) for s in p["sessions"]]} for p in projects],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not projects:
        print("no Antigravity visual projects found", file=sys.stderr)
        return 1
    home = os.path.expanduser("~")
    for p in projects:
        folder = (p["folder"] or "-").replace(home, "~", 1)
        print(f"{p['id'][:8]}  {p['name']:<24}  {len(p['sessions']):>3} conversations  {folder}")
        for s in p["sessions"][: args.limit or None]:
            print(f"    {s.id[:8]}  {(s.updated_at or '')[:16]:<16}  {s.title}")
    return 0


def cmd_transfer(args) -> int:
    if args.project:
        return cmd_transfer_project(args)
    res = _do_import(_load(args.source, args.session), args)
    if res is None:
        return 2
    if not res or res.get("target") != "antigravity":
        return 0
    return _launch(
        "antigravity", None, res["cwd"], res["title"], [], res.get("prompt"),
        False, res.get("surface"),
    )


def _add_import_opts(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--to", required=True,
        help="target tool: claude, codex, antigravity or antigravity-ide",
    )
    p.add_argument("--cwd", help="workspace to attach the session to (default: the source session's, else current dir)")
    p.add_argument(
        "--handoff",
        action="store_true",
        help="write a Markdown handoff into the workspace instead of a native session",
    )
    p.add_argument("--no-index", action="store_true", help="codex: do not register the thread in Codex's index")
    p.add_argument("--copy", action="store_true", help="copy the resume command or prompt to the clipboard")
    p.add_argument("--dry-run", action="store_true", help="print what would be imported and write nothing")
    p.add_argument(
        "--no-desktop", action="store_true",
        help="claude: write only the Claude Code transcript, do not list it in the Claude app's Code sidebar",
    )
    p.add_argument(
        "--name",
        help="link source and imported session under this shared name (default: the source's name, if any)",
    )
    _add_budget(p)


# --- shared names -------------------------------------------------------------


def _resume_hint(link: Link) -> str:
    if link.tool == "claude":
        return f"cd {shlex.quote(link.cwd or '.')} && claude --resume {link.session_id}"
    if link.tool == "codex":
        return f"cd {shlex.quote(link.cwd or '.')} && codex resume {link.session_id}"
    where = f" ({link.cwd})" if link.cwd else ""
    return f"open the workspace{where} in Antigravity and pick the conversation \"{link.title}\""


def _find_session(tool: str, selector: str) -> Session:
    tool = resolve(tool)
    return pick(ADAPTERS[tool].list_sessions(), _session_id(tool, selector), os.getcwd())


def cmd_name_add(args) -> int:
    reg = _registry()
    try:
        reg.add_name(args.name, args.description or "")
        print(f"created name {args.name}")
        for tool, sel in zip(args.link[0::2], args.link[1::2]) if args.link else ():
            s = _find_session(tool, sel)
            reg.link(args.name, s.tool, s.id, s.title, s.cwd)
            print(f"  linked {s.tool} {s.id}  {s.title}")
    finally:
        reg.close()
    return 0


def cmd_name_link(args) -> int:
    s = _find_session(args.tool, args.session)
    reg = _registry()
    try:
        prev = reg.link(args.name, s.tool, s.id, s.title, s.cwd, create=not args.no_create)
        for p in reg.pendings(args.name):
            if p.tool == s.tool:
                reg.drop_pending(p.id)
    finally:
        reg.close()
    print(f"{args.name} -> {s.tool} {s.id}  {s.title}")
    if prev:
        print(f"  (moved from name {prev})")
    return 0


def cmd_name_unlink(args) -> int:
    tool = resolve(args.tool)
    reg = _registry()
    try:
        matches = [l for l in reg.links(tool=tool) if l.session_id.startswith(args.session)]
        if len(matches) != 1:
            raise NotFound(
                f"{len(matches)} linked {tool} sessions match {args.session!r}" if matches
                else f"no linked {tool} session matches {args.session!r}"
            )
        name = reg.unlink(tool, matches[0].session_id)
    finally:
        reg.close()
    print(f"unlinked {tool} {matches[0].session_id} from {name}")
    return 0


def cmd_name_list(args) -> int:
    reg = _registry(sync="")
    try:
        rows = reg.names()
    finally:
        reg.close()
    if args.json:
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("no names yet; create one with: ctxshare name add <name>", file=sys.stderr)
        return 1
    for r in rows:
        tools = ",".join(sorted((r["tools"] or "").split(","))) or "-"
        desc = f"  {r['description']}" if r["description"] else ""
        print(f"{r['name']:<24} {r['sessions']:>3} sessions  {tools:<26}{desc}")
    return 0


def cmd_name_show(args) -> int:
    reg = _registry()
    try:
        if not reg.has_name(args.name):
            raise NotFound(f"name {args.name!r} not found")
        outcomes = sync_pending(reg, args.name)
        links = reg.links(args.name)
    finally:
        reg.close()
    waiting = [o for o in outcomes if o.status != "linked"]
    if args.json:
        data = {
            "links": [asdict(l) for l in links],
            "pending": [
                {**asdict(o.pending), "status": o.status, "candidates": [asdict(c) for c in o.candidates]}
                for o in waiting
            ],
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(args.name)
    if not links and not waiting:
        print("  (no sessions linked)")
    current = set()
    for l in links:
        mark = "*" if l.tool not in current else " "
        current.add(l.tool)
        origin = f"imported from {l.source_tool} {l.source_id[:8]}" if l.origin == "import" and l.source_id else l.origin
        print(f" {mark} {l.tool:<11} {l.session_id}  {l.linked_at[:16]}  {origin:<30}  {l.title}")
    for o in waiting:
        _print_waiting(o)
    if links:
        print("\n* = what @%s resolves to for that tool" % args.name)
    return 0


def _print_waiting(o) -> None:
    p = o.pending
    rel = os.path.relpath(p.handoff, p.cwd)
    print(f" ~ {p.tool:<11} {'(pending)':<36}  {p.created_at[:16]}  waiting for a conversation that reads {rel}")
    if o.status == "ambiguous":
        print(f"     {len(o.candidates)} new {p.tool} conversations could be it; pick one with:")
        for c in o.candidates:
            print(f"       ctxshare name link {p.name} {p.tool} {c.id}   # {c.title}")


def cmd_name_sync(args) -> int:
    reg = _registry()
    try:
        outcomes = sync_pending(reg, args.name)
    finally:
        reg.close()
    if not outcomes:
        print("nothing pending")
        return 0
    for o in outcomes:
        if o.status == "linked":
            s = o.candidates[0] if o.candidates else None
            print(f"{o.pending.name}: linked {o.pending.tool} {s.id if s else '(already linked by hand)'}")
        else:
            print(f"{o.pending.name}:")
            _print_waiting(o)
    return 0


def cmd_name_rename(args) -> int:
    reg = _registry()
    try:
        reg.rename(args.old, args.new)
    finally:
        reg.close()
    print(f"renamed {args.old} -> {args.new}")
    return 0


def cmd_name_rm(args) -> int:
    reg = _registry()
    try:
        n = reg.remove_name(args.name)
    finally:
        reg.close()
    print(f"removed name {args.name} and its {n} links (the sessions themselves are untouched)")
    return 0


def _hit_line(h, home: str) -> str:
    cwd = (h.cwd or "-").replace(home, "~", 1)
    when = (h.updated_at or ("not on disk" if not h.on_disk else ""))[:16]
    extra = ""
    if h.source:
        src_tool, _, src_id = h.source.partition(" ")
        extra = f"  (imported from {src_tool} {src_id[:8]})"
    tag = f"  [{', '.join(h.matched)}]" if h.matched else ""
    return f"{h.tool:<11} {h.session_id:<36}  {when:<16}  {cwd[-36:]:<36}  {h.title[:60]}{extra}{tag}"


def cmd_find(args) -> int:
    tools = [resolve(t) for t in args.tool] if args.tool else None
    reg = _registry(sync="")
    try:
        res = find_contexts(args.key, reg, tools, deep=args.deep)
    finally:
        reg.close()
    unnamed = res.unnamed[: args.limit] if args.limit else res.unnamed
    if args.json:
        print(json.dumps(
            {
                "key": res.key,
                "names": [
                    {"name": g.name, "description": g.description,
                     "sessions": [asdict(h) for h in g.hits],
                     "pending": [asdict(p) for p in g.pending]}
                    for g in res.groups
                ],
                "unnamed": [asdict(h) for h in unnamed],
            },
            ensure_ascii=False, indent=2,
        ))
        return 0 if res.groups or unnamed else 1
    if not res.groups and not unnamed:
        hint = "" if args.deep else " (try --deep to search inside transcripts)"
        print(f"nothing matches {res.key!r}{hint}", file=sys.stderr)
        return 1
    home = os.path.expanduser("~")
    for g in res.groups:
        print(f"{g.name}" + (f"  - {g.description}" if g.description else ""))
        for h in g.hits:
            print("  " + _hit_line(h, home))
        for p in g.pending:
            rel = os.path.relpath(p.handoff, p.cwd)
            print(f"  {p.tool:<11} {'(pending)':<36}  {p.created_at[:16]:<16}  waiting for a conversation that reads {rel}")
        print()
    if unnamed:
        print(f"without a shared name ({len(unnamed)}" + (f" of {len(res.unnamed)}" if len(unnamed) < len(res.unnamed) else "") + ")")
        for h in unnamed:
            print("  " + _hit_line(h, home))
        print("\ngive one a name with: ctxshare name link <name> <tool> <id>")
    return 0


# --- open: start the right agent on the right session -------------------------

AGENT_BINARIES = {"claude": "claude", "codex": "codex"}

# Agent CLIs that desktop apps bundle without putting them on PATH.
BUNDLED_BINARIES = {
    "codex": [
        "~/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        "~/Applications/Codex.app/Contents/Resources/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    ],
}


def _agent_binary(tool: str) -> Optional[str]:
    if shutil.which(AGENT_BINARIES[tool]):
        return AGENT_BINARIES[tool]  # on PATH: keep the short name in printed commands
    for candidate in BUNDLED_BINARIES.get(tool, []):
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _is_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _open_target(key: str, tool: Optional[str], reg: Registry):
    """Resolve KEY (+ optional TOOL) to ('session', Hit) | ('import', Hit, name) | ('pending', Pending)."""
    res = find_contexts(key, reg)
    name = _name_selector(key)
    if name:
        groups = [g for g in res.groups if g.name == name]
        if not groups:
            raise NotFound(f"name {name!r} not found")
        group = groups[0]
    else:
        everything = [h for g in res.groups for h in g.hits if h.matched] + res.unnamed
        by_id = [h for h in everything if "id" in h.matched]
        cands = by_id or everything
        if not cands:
            raise NotFound(f"nothing matches {key!r} (see: ctxshare find {key} --deep)")
        owners = {h.name or f"{h.tool} {h.session_id}" for h in cands}
        if len(owners) > 1:
            lines = "\n".join(
                f"  {h.tool:<11} {h.session_id}  {(h.name or '-'):<16}  {h.title[:60]}" for h in cands[:15]
            )
            raise NotFound(f"{key!r} matches {len(owners)} different contexts; use a longer key:\n{lines}")
        hit = cands[0]
        if not hit.name:
            if tool and tool != hit.tool:
                return ("import", hit, None)
            return ("session", hit)
        group = [g for g in res.groups if g.name == hit.name][0]
        if not tool:
            return ("session", hit)

    members = [h for h in group.hits if h.on_disk]
    if tool:
        mine = [h for h in members if h.tool == tool]
        if mine:
            latest = reg.links(group.name, tool)
            pinned = [h for h in mine if latest and h.session_id == latest[0].session_id]
            return ("session", (pinned or sorted(mine, key=lambda h: h.updated_at or "", reverse=True))[0])
        waiting = [p for p in group.pending if p.tool == tool]
        if waiting:
            return ("pending", waiting[-1])
        if not members:
            raise NotFound(f"name {group.name!r} has no session on disk to start from")
        # Richest source first: Claude/Codex carry the chat, Antigravity only artifacts.
        source = sorted(members, key=lambda h: (h.tool != "antigravity", h.updated_at or ""), reverse=True)[0]
        return ("import", source, group.name)
    if not members:
        raise NotFound(f"name {group.name!r} has no session on disk")
    return ("session", sorted(members, key=lambda h: h.updated_at or "", reverse=True)[0])


def _launch(tool: str, session_id: Optional[str], cwd: Optional[str], title: str,
            extra: List[str], prompt: Optional[str], dry: bool, surface: Optional[str] = None) -> int:
    if cwd and not os.path.isdir(cwd):
        raise NotFound(f"workspace {cwd} no longer exists")
    if tool == "antigravity":
        if not cwd:
            raise NotFound("Antigravity needs a workspace directory")
        if surface == "antigravity-ide":
            cmd = antigravity.ide_command(cwd)
            what = f'paste the prompt (copied to the clipboard):\n  {prompt}' if prompt else f'pick the conversation "{title}"'
        else:
            if dry:
                print(f"open Antigravity Manager project for {shlex.quote(cwd)}")
                if prompt:
                    print("and start a conversation with the handoff prompt")
                return 0
            try:
                cmd, project_id = antigravity.open_manager(cwd, prompt)
            except RuntimeError as exc:
                print(f"could not prepare Antigravity Manager: {exc}", file=sys.stderr)
                return 2
            what = f"opened visual project {project_id}"
        if dry:
            print(" ".join(shlex.quote(c) for c in cmd))
            print(f"then {what}")
            return 0
        if prompt and surface == "antigravity-ide":
            _copy(prompt)
        code = subprocess.run(cmd, check=False).returncode
        if code != 0:
            print("could not start Antigravity (is it installed?)", file=sys.stderr)
            return code
        if prompt and surface != "antigravity-ide" and not antigravity.submit_manager_prompt():
            print(
                "Antigravity opened with the handoff ready, but automatic Send failed; press Return to import it.",
                file=sys.stderr,
            )
            return 3
        print(f"opened {'Antigravity IDE' if surface == 'antigravity-ide' else 'Antigravity Manager'} on {cwd}; {what}")
        return 0

    binary = _agent_binary(tool) or AGENT_BINARIES[tool]
    args = [binary, "--resume", session_id] if tool == "claude" else [binary, "resume", session_id]
    args += extra
    if dry:
        print(f"cd {shlex.quote(cwd or os.getcwd())} && " + " ".join(shlex.quote(a) for a in args))
        return 0
    if not _is_terminal():
        # Both agents are interactive terminal apps: without a terminal they would
        # fall into non-interactive mode instead of reopening the session.
        print("not running in a terminal; start it yourself with:", file=sys.stderr)
        print(f"cd {shlex.quote(cwd or os.getcwd())} && " + " ".join(shlex.quote(a) for a in args))
        return 3
    if not _agent_binary(tool):
        hint = " The Codex desktop app lists the thread as well." if tool == "codex" else ""
        raise NotFound(f"{binary} not found on PATH or in a known app bundle.{hint}")
    if cwd:
        os.chdir(cwd)  # Claude Code finds sessions by project directory
    print(f"starting {TOOL_NAMES[tool]} in {cwd or os.getcwd()} on session {session_id}", file=sys.stderr)
    sys.stdout.flush()
    os.execvp(binary, args)
    return 0  # not reached


def cmd_open(args) -> int:
    tool = resolve(args.tool) if args.tool else None
    surface = "antigravity-ide" if args.tool and args.tool.lower() in ("antigravity-ide", "agy-ide") else tool
    extra = list(getattr(args, "agent_args", []))
    reg = _registry(sync="")
    try:
        target = _open_target(args.key, tool, reg)
    finally:
        reg.close()

    if target[0] == "session":
        h = target[1]
        return _launch(h.tool, h.session_id, h.cwd, h.title, extra, None, args.print, surface)

    if target[0] == "pending":
        p = target[1]
        rel = os.path.relpath(p.handoff, p.cwd)
        prompt = (f"Read {rel} in full. It is the transcript of a previous session in another AI tool. "
                  "Summarize the goal, what was done and what is still open, then wait for my next instruction.")
        return _launch(p.tool, None, p.cwd, "", extra, prompt, args.print, surface)

    _, src, name = target
    if args.print:
        print(f"{TOOL_NAMES[tool]} has no session for this context yet: would import "
              f"{TOOL_NAMES[src.tool]} {src.session_id} into it, then start it")
        return 0
    print(f"{TOOL_NAMES[tool]} has no session for this context yet; importing from "
          f"{TOOL_NAMES[src.tool]} {src.session_id[:8]} first.\n", file=sys.stderr)
    ctx = _load(src.tool, src.session_id)
    imp = argparse.Namespace(
        to=tool, cwd=None, handoff=False, no_index=False, copy=False, dry_run=False,
        name=args.name or name, max_chars=args.max_chars, tool_chars=args.tool_chars, tools=args.tools,
    )
    res = _do_import(ctx, imp)
    if not res:
        return 2
    print()
    if res.get("native"):
        return _launch(tool, res["id"], res["cwd"], res["title"], extra, None, False)
    return _launch(tool, None, res["cwd"], res["title"], extra, res.get("prompt"), False, res.get("surface"))


def cmd_resume(args) -> int:
    reg = _registry(sync=args.name)
    try:
        if args.tool:
            links = [reg.resolve(args.name, resolve(args.tool))]
        else:
            if not reg.has_name(args.name):
                raise NotFound(f"name {args.name!r} not found")
            seen, links = set(), []
            for l in reg.links(args.name):
                if l.tool not in seen:
                    seen.add(l.tool)
                    links.append(l)
            pending = [p for p in reg.pendings(args.name) if p.tool not in seen]
    finally:
        reg.close()
    if args.exec:
        if len(links) != 1 or links[0].tool == "antigravity":
            raise ValueError("--exec needs one tool that has a CLI resume: claude or codex")
        l = links[0]
        if l.cwd and os.path.isdir(l.cwd):
            os.chdir(l.cwd)
        cmd = ["claude", "--resume", l.session_id] if l.tool == "claude" else ["codex", "resume", l.session_id]
        os.execvp(cmd[0], cmd)
    for l in links:
        print(f"{l.tool:<11} {_resume_hint(l)}")
    for p in pending if not args.tool else ():
        rel = os.path.relpath(p.handoff, p.cwd)
        print(f"{p.tool:<11} pending: open {p.cwd} in {TOOL_NAMES[p.tool]} and ask it to read {rel}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ctxshare",
        description="Export and import session context between Claude Code, Codex and Antigravity.",
        epilog="SESSION is 'latest' (newest in the current directory, else newest overall), an id, an id prefix, "
        "a transcript path, or a shared name ('@name' or just 'name'). Tools: claude (cc), codex, antigravity (agy).",
    )
    p.add_argument("--version", action="version", version=f"ctxshare {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="list sessions of every tool")
    s.add_argument("-t", "--tool", action="append", help="only this tool (repeatable)")
    s.add_argument("-n", "--limit", type=int, default=25, help="how many to show (0 = all)")
    s.add_argument("--here", action="store_true", help="only sessions whose workspace is the current directory")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="print a session as a Markdown handoff")
    s.add_argument("tool")
    s.add_argument("session", nargs="?", default="latest")
    _add_budget(s)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("export", help="export a session to a portable bundle (.ctx.json) or Markdown")
    s.add_argument("tool")
    s.add_argument("session", nargs="?", default="latest")
    s.add_argument("-o", "--output", help="output file ('-' for stdout)")
    s.add_argument("-f", "--format", choices=("json", "md"))
    _add_budget(s)
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("import", help="import a .ctx.json bundle into a tool")
    s.add_argument("bundle", help="bundle file ('-' for stdin)")
    _add_import_opts(s)
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("transfer", help="export from one tool and import into another in one step")
    s.add_argument("source", help="source tool")
    s.add_argument("session", nargs="?", default="latest")
    s.add_argument(
        "--project",
        help="antigravity: import every conversation of this visual project (name, id or folder)",
    )
    _add_import_opts(s)
    s.set_defaults(func=cmd_transfer)

    s = sub.add_parser("projects", help="list Antigravity visual projects and their conversations")
    s.add_argument("-n", "--limit", type=int, default=5, help="conversations to show per project (0 = all)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_projects)

    s = sub.add_parser("name", help="shared names: one name for the matching session in each tool")
    nsub = s.add_subparsers(dest="name_cmd", required=True)
    n = nsub.add_parser("add", help="create a name, optionally linking sessions right away")
    n.add_argument("name")
    n.add_argument("-d", "--description")
    n.add_argument(
        "--link", nargs=2, action="extend", metavar=("TOOL", "SESSION"),
        help="link a session at creation (repeatable): --link codex 0193a7e2 --link agy 8e5b1d72",
    )
    n.set_defaults(func=cmd_name_add)
    n = nsub.add_parser("link", help="link a tool's session to a name (creates the name if needed)")
    n.add_argument("name")
    n.add_argument("tool")
    n.add_argument("session", nargs="?", default="latest")
    n.add_argument("--no-create", action="store_true", help="fail if the name does not exist yet")
    n.set_defaults(func=cmd_name_link)
    n = nsub.add_parser("unlink", help="remove a session from its name")
    n.add_argument("tool")
    n.add_argument("session", help="session id or id prefix")
    n.set_defaults(func=cmd_name_unlink)
    n = nsub.add_parser("list", help="list names")
    n.add_argument("--json", action="store_true")
    n.set_defaults(func=cmd_name_list)
    n = nsub.add_parser("show", help="show the sessions behind a name, per tool")
    n.add_argument("name")
    n.add_argument("--json", action="store_true")
    n.set_defaults(func=cmd_name_show)
    n = nsub.add_parser("sync", help="link sessions that were born from pending handoffs")
    n.add_argument("name", nargs="?")
    n.set_defaults(func=cmd_name_sync)
    n = nsub.add_parser("rename", help="rename a name")
    n.add_argument("old")
    n.add_argument("new")
    n.set_defaults(func=cmd_name_rename)
    n = nsub.add_parser("rm", help="delete a name and its links (sessions are untouched)")
    n.add_argument("name")
    n.set_defaults(func=cmd_name_rm)

    s = sub.add_parser(
        "find",
        help="find contexts by any key: an id from any tool, a name, a title or a path",
        description="Search every tool and the name registry. The key matches session ids (full, prefix or "
        "fragment) of any tool, the source of imported sessions, shared names, titles and workspace paths. "
        "A match that has a shared name shows the name with its sessions in every tool.",
    )
    s.add_argument("key")
    s.add_argument("-t", "--tool", action="append", help="only this tool (repeatable)")
    s.add_argument("--deep", action="store_true", help="also search inside transcripts and artifacts (slower)")
    s.add_argument("-n", "--limit", type=int, default=30, help="max sessions without a name to show (0 = all)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_find)

    s = sub.add_parser(
        "open",
        help="start the agent on the session that matches KEY (importing it first if needed)",
        description="KEY is anything 'find' accepts: an id or id prefix from any tool, a shared name, a title "
        "word. Without TOOL, opens the context in the tool where it was most recently active. With TOOL, "
        "opens that tool's session for the context; if it has none yet, imports the context into it first. "
        "Arguments after '--' go to the agent (e.g. -- --model opus).",
    )
    s.add_argument("key")
    s.add_argument("tool", nargs="?", help="claude, codex or antigravity")
    s.add_argument("--name", help="when importing, link the new session under this name")
    s.add_argument("--print", action="store_true", help="print what would run instead of starting the agent")
    _add_budget(s)
    s.set_defaults(func=cmd_open)

    s = sub.add_parser("resume", help="how to reopen a name's session in each tool")
    s.add_argument("name")
    s.add_argument("tool", nargs="?", help="only this tool")
    s.add_argument("--exec", action="store_true", help="run the resume command (claude or codex)")
    s.set_defaults(func=cmd_resume)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first "--" belongs to the agent that `open` starts; split it
    # off before argparse so no ctxshare option (like --print) can end up there.
    agent_args: List[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, agent_args = argv[:cut], argv[cut + 1 :]
    args = build_parser().parse_args(argv)
    if agent_args and args.cmd != "open":
        build_parser().error("arguments after '--' are only accepted by 'open'")
    args.agent_args = agent_args
    try:
        return args.func(args)
    except (NotFound, ValueError, OSError) as exc:
        print(f"ctxshare: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
