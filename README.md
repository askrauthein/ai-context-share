# ctxshare

Move the context of an AI coding session between **Claude Code** (CLI and the Claude app),
**Codex** and **Antigravity**: export a session from one tool and continue it in another, bring
a whole Antigravity visual project into Claude, and find any context by any key.

```console
$ ctxshare list -n 5
claude      4f8a2c1e  2026-12-02T18:57                      ~/proj/notes      add pagination to the users API...
codex       0193a7e2  2026-03-17T13:23  my-project          ~/proj/webapp     Fix the login redirect loop
antigravity 8e5b1d72  2025-11-24T13:41                      ~/proj/infra      Parse the CSV report export

$ ctxshare transfer agy --project webapp --to claude
Antigravity project webapp (30c8d6da-...): 2 conversations -> Claude Code in /Users/me/proj/webapp

imported Antigravity session 8e5b1d72-... into Claude Code
  workspace: /Users/me/proj/webapp
  written:   ~/.claude/projects/-Users-me-proj-webapp/b27f4e90-....jsonl
  desktop:   listed in the Claude app (Code) under /Users/me/proj/webapp
  name:      webapp -> claude b27f4e90-...
...
```

Pure Python (3.9+), no dependencies. macOS is needed for the Claude app and the Antigravity
Manager integration; listing, exporting and importing transcripts work anywhere.

## Contents

- [Install](#install)
- [Use it from Claude without learning the commands](#use-it-from-claude-without-learning-the-commands)
- [Commands](#commands)
- [Antigravity visual projects into Claude](#antigravity-visual-projects-into-claude)
- [Shared names](#shared-names)
- [Finding and opening a context](#finding-and-opening-a-context)
- [How each tool is read and written](#how-each-tool-is-read-and-written)
- [Bundle format](#bundle-format)
- [Configuration](#configuration)
- [Tests](#tests)

## Install

```sh
pipx install git+https://github.com/askrauthein/ai-context-share   # or: pip install --user git+...
uvx --from git+https://github.com/askrauthein/ai-context-share ctxshare list   # run without installing
```

From a checkout: `pip install --user -e .`, or without installing `PYTHONPATH=src python3 -m ctxshare ...`.

## Use it from Claude without learning the commands

The repository is also a Claude Code plugin marketplace with one plugin, `ctxshare`, whose skill
knows every command below. Install it once:

```
/plugin marketplace add askrauthein/ai-context-share
/plugin install ctxshare@ctxshare
```

Then ask in your own words, in Claude Code or in the Claude app's Code tab:

- "import my OpenPalm project from Antigravity into Claude"
- "continue the redis conversation in Codex"
- "which sessions talk about pagination?"
- or `/ctxshare bring the latest Antigravity chat here`

The skill finds the ids, projects and options itself (with `list`, `projects` and `find`), asks
when something is ambiguous, and runs `ctxshare` (installed, or through `uvx` when it is not).

## Commands

| Command | What it does |
|---|---|
| `ctxshare list [-t TOOL] [--here] [-n N] [--json]` | Sessions of every tool, newest first, with their shared name |
| `ctxshare projects [-n N] [--json]` | Antigravity visual projects, their folder and conversations |
| `ctxshare show TOOL [SESSION]` | Print a session as a Markdown handoff |
| `ctxshare export TOOL [SESSION] [-o FILE] [-f json\|md]` | Write a portable bundle (`.ctx.json`) or Markdown |
| `ctxshare import BUNDLE --to TOOL` | Load a bundle into a tool (`-` reads stdin) |
| `ctxshare transfer TOOL [SESSION] --to TOOL` | Export and import in one step |
| `ctxshare transfer agy --project PROJECT --to TOOL` | Import every conversation of an Antigravity visual project |
| `ctxshare find KEY [--deep] [-t TOOL] [-n N] [--json]` | Find contexts by any key: an id from any tool, a name, a title or a path |
| `ctxshare open KEY [TOOL] [--print] [-- AGENT_ARGS]` | Start the agent on the matching session, importing it first if that tool has none |
| `ctxshare name add\|link\|unlink\|list\|show\|sync\|rename\|rm` | Manage shared names (see below) |
| `ctxshare resume NAME [TOOL] [--exec]` | How to reopen a name's session in each tool |

`TOOL` is `claude` (`cc`, `claude-code`), `codex`, `antigravity` (`agy`, `ag`: the Manager) or
`antigravity-ide` (`agy-ide`). `SESSION` is `latest` (the newest session in the current directory,
else the newest overall), an id, an id prefix, a transcript path, or a shared name.

Import options (`import`, `transfer`):

- `--cwd DIR`: workspace the session belongs to. Defaults to the source session's directory when
  it exists, else the current directory.
- `--name NAME`: link source and imported session under this shared name (default: the source's
  name; for `--project`, the project's name).
- `--project PROJECT` (`transfer agy` only): every conversation of that visual project.
- `--no-desktop`: Claude only, write the Claude Code transcript without listing it in the Claude
  app's Code sidebar.
- `--handoff`: write a Markdown file into the workspace instead of a native session.
- `--no-index`: Codex only, do not register the thread in Codex's index.
- `--copy`: copy the resume command or prompt to the clipboard (macOS).
- `--dry-run`: print what would be imported, write nothing.

Context budget (all commands that render):

- `--tools summary|full|none`: tool calls and their output, shortened (default), whole or dropped.
- `--tool-chars N`: per tool call/output cap in summary mode (default 1500).
- `--max-chars N`: cap for the whole transcript (default 150000, 0 = none); the first prompt and
  the most recent turns are kept, with a marker where turns were dropped.

## Antigravity visual projects into Claude

The Antigravity Manager groups conversations in visual projects, each tied to a folder.
`ctxshare` brings a project, with all its conversations, into Claude:

```console
$ ctxshare projects
30c8d6da  ai-context-share            1 conversations  ~/proj/ai-context-share
    cb0b48f3  2026-12-02T22:39  Import Antigravity To Claude
3b85c939  OpenPalm                    2 conversations  ~/proj/OpenPalm
    46df3b7d  2026-04-22T14:32  Adding Help Command Support
    d7515c92  2026-04-22T12:19  Implementing Project Box Management

$ ctxshare transfer agy --project OpenPalm --to claude
```

- `PROJECT` is the project's name (case-insensitive), id, id prefix or folder.
- Every top-level conversation (subagent conversations are skipped) becomes a resumable Claude
  Code session in the project's folder, imported oldest first so the newest is on top.
- Each session is also listed in the **Claude app**, Code tab sidebar, under the project's folder,
  titled `[antigravity] <title>`. A single `transfer agy SESSION --to claude` does the same.
- The project's name becomes a shared name holding every conversation in both tools.
- Running it again skips conversations already imported (and lists them in the app if they were
  imported with `--no-desktop` before).
- A project with no folder on this machine needs `--cwd DIR`.
- `--to codex` works the same way, without the Claude app part.

What comes across: the title, workspace, project, the text of every prompt and reply, and the
agent's artifacts (task list, implementation plan, walkthrough). The agent's tool calls and their
output are not available outside Antigravity (see below).

Project names and folders come from the running Manager's local API; when it is closed they are
read from its index, so `projects` and imports work with the Manager closed too.

## Shared names

Each tool gives a session its own id (Claude Code and Antigravity a random UUID, Codex a
time-ordered UUIDv7). A shared name ties them together, so one word finds the matching session in
every tool:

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

| Command | What it does |
|---|---|
| `name add NAME [-d DESC] [--link TOOL SESSION ...]` | Create a name, optionally linking sessions |
| `name link NAME TOOL [SESSION] [--no-create]` | Link a session (creates the name unless `--no-create`) |
| `name unlink TOOL SESSION` | Remove a session from its name |
| `name list [--json]` | Names with their session count and tools |
| `name show NAME [--json]` | Sessions behind a name, per tool, and pending links |
| `name sync [NAME]` | Link sessions born from pending handoffs |
| `name rename OLD NEW`, `name rm NAME` | Rename, or delete a name and its links (sessions are untouched) |

- A name works wherever a `SESSION` is accepted: `my-project` or `@my-project` (use the `@` form
  if a name could be mistaken for an id prefix). Names use letters, digits, `.`, `_` or `-`.
- A name can hold several sessions of the same tool; it resolves to the most recently linked one
  (marked `*`). A session belongs to at most one name.
- `transfer`/`import` link the new session to the source's name automatically, or to `--name`;
  bundles carry the name, so importing on another machine links it there too.
- Targets whose session does not exist yet (Antigravity, or any tool with `--handoff`) get a
  **pending** link (`~` in `name show`). It is resolved the next time the name is used (`name
  show`, `resume`, `list`, `@name` or `name sync`) by finding the conversation that was asked to
  read the handoff file: in the transcript for Claude Code and Codex, in the Manager's index for
  Antigravity. If Antigravity's index has not caught up yet, the one new conversation in that
  workspace is linked; if several qualify, `name show` lists them with the `ctxshare name link ...`
  command to pick one.

Typical flow, no ids typed by hand:

```console
$ ctxshare transfer codex latest --to claude --name my-project   # names the Codex session, creates + links Claude's
$ ctxshare transfer codex my-project --to agy                    # opens Antigravity with the handoff
$ ctxshare resume my-project                                     # Antigravity conversation is now linked
```

## Finding and opening a context

`ctxshare find KEY` does not need to know which tool a key belongs to. It matches session ids of
every tool (full, prefix or fragment), the source of imported sessions, names, titles and workspace
paths; a hit that has a name brings the name's sessions in every other tool:

```console
$ ctxshare find 4f8a2c1e-7b3d-4e9a-9c51-2d6e8f0a3b7c
my-project
  claude      4f8a2c1e-7b3d-4e9a-9c51-2d6e8f0a3b7c  2026-12-02T19:55  ~/proj/notes   add pagination to the users API  [id]
  codex       0193a7e2-1c4f-7d8b-9e2a-5f6c3b8d1a04  2026-03-17T13:23  ~/proj/webapp  Fix the login redirect loop
  antigravity (pending)                             2026-12-02T19:49  waiting for a conversation that reads .ctxshare/codex-0193a7e2.md
```

`[...]` says which field matched (`id`, `source`, `name`, `title`, `cwd`, `content`). Sessions
without a name are listed apart, with the command to name them. `--deep` also searches inside
transcripts, Antigravity chats and artifacts (slower).

`ctxshare open KEY [TOOL]` takes the same keys and starts the agent in the session's workspace:

```console
$ ctxshare open my-project                         # the tool where my-project was most recently active
$ ctxshare open 0193a7e2 claude                   # Codex id, opened in Claude Code
$ ctxshare open my-project codex -- --model gpt-5 # anything after -- goes to the agent
$ ctxshare open my-project agy --print            # show what would happen, start nothing
```

- With `TOOL`, it reuses that tool's session for the context. If there is none, it imports the
  context first (from Claude Code or Codex when available, since they carry tool calls) and links
  the new session to the name, so the next `open` reuses it.
- Claude Code and Codex are started with `claude --resume <id>` / `codex resume <id>` in the
  session's directory, replacing the ctxshare process. They are interactive: without a terminal,
  `open` only prints the command (exit code 3). `open` finds the `codex` CLI bundled in
  `ChatGPT.app` when it is not on `PATH`.
- For Antigravity, `open` uses the Manager's local API to find or create the visual project for the
  workspace, opens an `antigravity://open` deep link with the handoff prompt, and submits it to
  create the conversation. `antigravity-ide` instead opens the folder in a new IDE window and
  copies the prompt.
- `transfer ... --to antigravity` performs those same steps immediately.
- A key that matches more than one context is refused with the list of candidates.

## How each tool is read and written

| Tool | Where sessions live | Export | Import |
|---|---|---|---|
| Claude Code | `~/.claude/projects/<cwd-slug>/<id>.jsonl` | Full conversation: prompts, replies, tool calls and results. Follows the live branch (rewinds are skipped), drops injected reminders and meta records. | Native transcript, resumable with `claude --resume <id>`; titled `[source] title`; also listed in the Claude app (below). |
| Claude app (Code tab) | `~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<id>.json` | Through Claude Code: each entry points at a Claude Code transcript. | One entry per imported session, with its transcript id (`cliSessionId`), folder and title, so the app lists it under that folder. Written only when the app has stored Code sessions before; `deleted_*` markers are left alone. |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, older ones compressed to `.jsonl.zst`; titles in the `threads` table of `state_*.sqlite` and `session_index.jsonl` | Full conversation; drops injected environment/AGENTS.md/permission messages. Reads compressed rollouts (Python 3.14+ or the `zstd` command). | Native rollout, resumable with `codex resume <id>`; the ctxshare header goes in a developer message so the thread is titled by its real first prompt; registered in `session_index.jsonl` and the `threads` table. |
| Antigravity | `~/.gemini/antigravity`: `conversations/*.pb` (encrypted), `brain/<id>/*.md`, `agyhub_summaries_proto.pb`, `conversation_summaries.db` | Title, workspace, visual project, the text of prompts and replies and the agent's artifacts (task list, implementation plan, walkthrough). The conversations are encrypted at rest; the text comes from the Manager's search index in `conversation_summaries.db` (opened read-only), which keeps prompts and replies but not the agent's tool calls. | Markdown handoff in `<workspace>/.ctxshare/`, then the Manager project for the workspace is found or created and the prompt that reads the handoff is sent in a new conversation. |

An imported session is a replay as text: tool calls and results become text inside the assistant
turns, and the receiving model is told to re-check files before acting. Reasoning/thinking blocks
are not carried (they are encrypted or signed by each vendor).

The session formats are undocumented internals of each tool and can change between versions; the
tests pin the shapes this version understands.

## Bundle format

`ctxshare/v1` JSON: `source_tool`, `source_id`, `title`, `cwd`, `project`, timestamps, `model`,
`name`, `messages` (`role`, `kind` = `text|tool_call|tool_result|summary`, `text`, `tool_name`,
`timestamp`), `artifacts` (`name`, `content`, `kind`, `summary`) and `notes`. Bundles are written
with mode 600: they contain full tool output, which may include secrets.

## Configuration

| Variable | Default | What |
|---|---|---|
| `CTXSHARE_CLAUDE_DIR` (or `CLAUDE_CONFIG_DIR`) | `~/.claude` | Claude Code data |
| `CTXSHARE_CLAUDE_DESKTOP_DIR` | `~/Library/Application Support/Claude` | Claude app data |
| `CTXSHARE_CODEX_DIR` (or `CODEX_HOME`) | `~/.codex` | Codex data |
| `CTXSHARE_ANTIGRAVITY_DIR` | `~/.gemini/antigravity` | Antigravity data |
| `CTXSHARE_HOME` | `~/.ctxshare` | Name registry |

The registry is `registry.sqlite` in `CTXSHARE_HOME`:

```sql
names(name PRIMARY KEY, description, created_at)
links(tool, session_id, name -> names.name, title, cwd,
      origin 'manual'|'import', source_tool, source_id, linked_at,
      PRIMARY KEY (tool, session_id))
pending(name, tool, cwd, handoff, source_tool, source_id, known_ids, created_at, created_ts)
```

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The tests point every data directory at temporary folders, so they never touch real sessions.
