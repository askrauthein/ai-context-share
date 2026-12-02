# ctxshare

Move the context of an AI coding session between **Claude Code**, **Codex** and
**Antigravity**: export a session from one tool and continue it in another.

```console
$ ctxshare list -n 5
claude      4f8a2c1e  2026-12-02T18:57  ~/proj/notes   add pagination to the users API...
codex       0193a7e2  2026-03-17T13:23  ~/proj/webapp  Fix the login redirect loop
antigravity 8e5b1d72  2025-11-24T13:41  ~/proj/infra   Parse the CSV report export

$ ctxshare transfer codex 0193a7e2 --to claude
imported Codex session 0193a7e2-... into Claude Code
  workspace: /Users/me/proj/webapp
  written:   ~/.claude/projects/-Users-me-proj-webapp/b27f4e90-....jsonl

resume with:
  cd /Users/me/proj/webapp && claude --resume b27f4e90-...
```

Pure Python (3.9+), no dependencies.

## Install

```sh
pipx install /path/to/context-share      # or: pip install --user -e /path/to/context-share
```

Without installing: `PYTHONPATH=src python3 -m ctxshare ...`

## Commands

| Command | What it does |
|---|---|
| `ctxshare list [-t TOOL] [--here] [-n N] [--json]` | Sessions of every tool, newest first |
| `ctxshare show TOOL [SESSION]` | Print a session as a Markdown handoff |
| `ctxshare export TOOL [SESSION] [-o FILE] [-f json\|md]` | Write a portable bundle (`.ctx.json`) or Markdown |
| `ctxshare import BUNDLE --to TOOL [--cwd DIR]` | Load a bundle into a tool |
| `ctxshare transfer TOOL [SESSION] --to TOOL` | Export and import in one step |
| `ctxshare transfer agy --project PROJECT --to TOOL` | Import every conversation of an Antigravity visual project |
| `ctxshare projects [-n N] [--json]` | Antigravity visual projects and their conversations |
| `ctxshare find KEY [--deep] [-t TOOL] [--json]` | Find contexts by any key: an id from any tool, a name, a title or a path |
| `ctxshare open KEY [TOOL] [--print] [-- AGENT_ARGS]` | Start the agent on the matching session, importing it first if that tool has none |

`TOOL` is `claude` (`cc`), `codex`, `antigravity` (`agy`, the Manager UI) or
`antigravity-ide` (`agy-ide`). `SESSION` is `latest`
(the newest session in the current directory, else the newest overall), an id,
an id prefix, or a transcript path.

Import options:

- `--cwd DIR`: workspace the session belongs to. Defaults to the source session's
  directory when it exists, else the current directory.
- `--handoff`: write a Markdown file into the workspace instead of a native session.
- `--no-index`: Codex only, do not register the thread in Codex's index.
- `--copy`: copy the resume command or prompt to the clipboard (macOS).
- `--dry-run`: print what would be imported, write nothing.
- `--no-desktop`: Claude only, write the Claude Code transcript without listing it in the
  Claude app's Code sidebar.

### Antigravity visual projects into Claude

```console
$ ctxshare projects
30c8d6da  ai-context-share            2 conversations  ~/proj/ai-context-share
    cb0b48f3  2026-12-02T22:39  Import Antigravity To Claude
    ...
$ ctxshare transfer agy --project ai-context-share --to claude
```

- `PROJECT` is the project's name, id, id prefix or folder.
- Every top-level conversation of the project (subagent conversations are skipped) becomes a
  resumable Claude Code session in the project's folder, oldest first.
- Each one is also listed in the Claude desktop app's Code sidebar, under the project's folder,
  titled `[antigravity] <title>`. The same happens for a single `transfer agy SESSION --to claude`.
- The project's name becomes a shared name holding every conversation in both tools
  (override with `--name`). Running it again skips conversations already imported.
- A project with no folder on this machine needs `--cwd DIR`.

Context budget (all commands that render):

- `--tools summary|full|none`: tool calls and their output, shortened (default), whole or dropped.
- `--tool-chars N`: per tool call/output cap in summary mode (default 1500).
- `--max-chars N`: cap for the whole transcript (default 150000); the first prompt and the
  most recent turns are kept, with a marker where turns were dropped.

## Shared names

Each tool gives a session its own id (Claude Code and Antigravity a random UUID, Codex a
time-ordered UUIDv7). A shared name ties them together, so one word finds the matching
session in every tool:

```console
$ ctxshare name add my-project --link codex 0193a7e2 --link agy 8e5b1d72
$ ctxshare transfer codex my-project --to claude      # the new Claude session joins the name
$ ctxshare name show my-project
my-project
 * antigravity 8e5b1d72-6a3f-...  2026-12-02T19:43  manual                       Parse the CSV report export
 * claude      b27f4e90-91c5-...  2026-12-02T19:44  imported from codex 0193a7e2 Fix the login redirect loop
 * codex       0193a7e2-1c4f-...  2026-12-02T19:43  manual                       Fix the login redirect loop
$ ctxshare resume my-project                      # resume command for every tool
$ ctxshare resume my-project claude --exec
```

- A name works wherever a `SESSION` is accepted: `my-project` or `@my-project`
  (use the `@` form if a name could be mistaken for an id prefix).
- A name can hold several sessions of the same tool; it resolves to the most recently
  linked one (marked `*`). A session belongs to at most one name.
- `transfer`/`import` link the new session to the source's name automatically, or to
  `--name NAME`; bundles carry the name, so importing on another machine links it there too.
- Targets whose session does not exist yet (Antigravity, or any tool with `--handoff`) get a
  **pending** link (`~` in `name show`). The session is linked automatically the next time
  the name is used (`name show`, `resume`, `list`, `@name`, or `name sync`):
  Claude Code and Codex by finding the transcript that mentions the handoff file;
  Antigravity, whose chats are encrypted, by finding the one conversation that did not
  exist at handoff time in that workspace. If several qualify, `name show` lists them with
  the `ctxshare name link ...` command to pick one.

Typical flow, no ids typed by hand:

```console
$ ctxshare transfer codex latest --to claude --name my-project   # names the Codex session, creates + links Claude's
$ ctxshare transfer codex my-project --to agy                    # Antigravity link is pending
  ... open the workspace in Antigravity, paste the printed prompt ...
$ ctxshare resume my-project                                     # Antigravity conversation is now linked
```
- `ctxshare list` shows each session's name.

### Finding a context by any key

`ctxshare find KEY` does not need to know which tool a key belongs to. It matches session ids
of every tool (full, prefix or fragment), the source of imported sessions, names, titles and
workspace paths; a hit that has a name brings the name's sessions in every other tool:

```console
$ ctxshare find 4f8a2c1e-7b3d-4e9a-9c51-2d6e8f0a3b7c
my-project
  claude      4f8a2c1e-7b3d-4e9a-9c51-2d6e8f0a3b7c  2026-12-02T19:55  ~/proj/notes   add pagination to the users API  [id]
  codex       0193a7e2-1c4f-7d8b-9e2a-5f6c3b8d1a04  2026-03-17T13:23  ~/proj/webapp  Fix the login redirect loop
  antigravity (pending)                             2026-12-02T19:49  waiting for a conversation that reads .ctxshare/codex-0193a7e2.md
```

`[...]` says which field matched (`id`, `source`, `name`, `title`, `cwd`, `content`). Sessions
without a name are listed apart, with the command to name them. `--deep` also searches inside
transcripts and artifacts, which finds sessions that merely mention the key (slower).

### Opening a context

`ctxshare open KEY [TOOL]` takes the same keys as `find` and starts the agent in the session's
workspace:

```console
$ ctxshare open my-project                         # the tool where my-project was most recently active
$ ctxshare open 0193a7e2 claude                   # Codex id, opened in Claude Code
$ ctxshare open my-project codex -- --model gpt-5 # anything after -- goes to the agent
$ ctxshare open my-project agy --print            # show what would happen, start nothing
```

- With `TOOL`, it reuses that tool's session for the context. If there is none, it imports
  the context first (from Claude Code or Codex when available, since they carry the chat)
  and links the new session to the name, so the next `open` reuses it.
- Claude Code and Codex are started with `claude --resume <id>` / `codex resume <id>` in the
  session's directory, replacing the ctxshare process. They are interactive: without a
  terminal, `open` only prints the command (exit code 3).
- For Antigravity, `open` uses the Manager's local API to find or create the visual project
  for the workspace, opens an `antigravity://open` deep link with the handoff prompt, and
  submits it to create the conversation.
  `antigravity-ide` instead opens the folder in a new IDE window and copies the prompt.
- `transfer ... --to antigravity` performs those same steps immediately: it writes the
  handoff, creates or reuses the visual project, and starts its new conversation.
- A key that matches more than one context is refused with the list of candidates.

Commands: `name add|link|unlink|list|show|sync|rename|rm`, `resume NAME [TOOL] [--exec]`.

The registry is `~/.ctxshare/registry.sqlite` (override the folder with `CTXSHARE_HOME`):

```sql
names(name PRIMARY KEY, description, created_at)
links(tool, session_id, name -> names.name, title, cwd,
      origin 'manual'|'import', source_tool, source_id, linked_at,
      PRIMARY KEY (tool, session_id))
```

## How each tool is read and written

| Tool | Where sessions live | Export | Import |
|---|---|---|---|
| Claude Code | `~/.claude/projects/<cwd-slug>/<id>.jsonl` | Full conversation: prompts, replies, tool calls and results. Follows the live branch (rewinds are skipped), drops injected reminders and meta records. | Native transcript, resumable with `claude --resume <id>`; titled `[source] title`. |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, older ones compressed to `.jsonl.zst` by Codex 0.17x; titles in the `threads` table of `state_*.sqlite` and `session_index.jsonl` | Full conversation; drops injected environment/AGENTS.md/permission messages. Reads compressed rollouts (Python 3.14+ or the `zstd` command). | Native rollout, resumable with `codex resume <id>`; the ctxshare header goes in a developer message so the thread is titled by its real first prompt; registered in `session_index.jsonl` and the `threads` table. `open` also finds the `codex` CLI bundled in `ChatGPT.app`. |
| Antigravity | `~/.gemini/antigravity`: `conversations/*.pb` (encrypted), `brain/<id>/*.md`, `agyhub_summaries_proto.pb`, `conversation_summaries.db` | Title, workspace, visual project, the text of prompts and replies (from the Manager's search index in `conversation_summaries.db`, opened read-only; the agent's tool calls are not indexed) and the agent's artifacts (task list, implementation plan, walkthrough). | Markdown handoff in `<workspace>/.ctxshare/` plus a prompt to paste into the agent. |

An imported session is a replay as text: tool calls and results become text inside
the assistant turns, and the receiving model is told to re-check files before acting.
Reasoning/thinking blocks are not carried (they are encrypted or signed by each vendor).

The Claude desktop app lists Code sessions from
`~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<id>.json`, each
pointing at a Claude Code transcript (`cliSessionId`) and its folder (`cwd`). Importing into
`claude` writes that file too, when the app has stored Code sessions before.

Overrides for the data directories: `CTXSHARE_CLAUDE_DIR` (or `CLAUDE_CONFIG_DIR`),
`CTXSHARE_CLAUDE_DESKTOP_DIR`,
`CTXSHARE_CODEX_DIR` (or `CODEX_HOME`), `CTXSHARE_ANTIGRAVITY_DIR`.

## Bundle format

`ctxshare/v1` JSON: `source_tool`, `source_id`, `title`, `cwd`, timestamps, `model`,
`messages` (`role`, `kind` = `text|tool_call|tool_result|summary`, `text`, `tool_name`,
`timestamp`), `artifacts` (`name`, `content`, `kind`, `summary`) and `notes`. Bundles
are written with mode 600: they contain full tool output, which may include secrets.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The session formats are undocumented internals of each tool and can change between
versions; the tests pin the shapes this version understands.
