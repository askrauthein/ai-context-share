---
name: ctxshare
description: Move, find and continue AI coding sessions between Claude Code, the Claude app, Codex and Antigravity with the ctxshare tool, without the user knowing its commands. Use when the user wants to bring a conversation or a whole Antigravity visual project into Claude, continue a session in another tool, list or search sessions across tools, reopen a context, or tie sessions together under one name. Triggers on requests like "import my Antigravity project into Claude", "continue this in Codex", "what sessions do I have about X", "open the login bug conversation in Claude", "importar do antigravity", "levar esta conversa para o codex".
argument-hint: "[what you want, in your own words]"
---

# ctxshare

The user describes what they want in their own words; you pick and run the `ctxshare` commands.
Never ask them for flags or ids: find those yourself with the read-only commands below.
Answer in the user's language.

What the user asked, if anything: $ARGUMENTS

## 1. Find the command

Use the first that works, and keep using it for the rest of the task (written `ctxshare` below):

1. `ctxshare --version`: installed.
2. `uvx --from git+https://github.com/askrauthein/ai-context-share ctxshare --version`: runs without installing (needs `uv`).
3. Neither: ask the user before installing, then `python3 -m pip install --user git+https://github.com/askrauthein/ai-context-share`.

## 2. Look before acting (read-only, run freely)

| To learn | Run |
|---|---|
| Sessions of every tool, newest first | `ctxshare list -n 20` (`-t claude\|codex\|agy`, `--here` for the current folder, `--json`) |
| Antigravity visual projects and their conversations | `ctxshare projects` (`-n 0` for every conversation, `--json`) |
| Anything matching a word, id, name or path | `ctxshare find KEY` (`--deep` also searches inside the conversations) |
| One session's content | `ctxshare show TOOL SESSION` |
| Shared names | `ctxshare name list`, `ctxshare name show NAME` |
| What an import would write | add `--dry-run` to `transfer` |

TOOL is `claude`, `codex`, `agy` (Antigravity Manager) or `agy-ide`. SESSION is `latest`, an id or id prefix,
or a shared name. When the request names something vaguely ("the redis one", "my OpenPalm project"),
resolve it with `find` or `projects`. If several match, show them and ask which one with AskUserQuestion;
never guess.

## 3. Do it

| The user wants | Run |
|---|---|
| A whole Antigravity visual project in Claude (Claude Code + the Claude app's Code sidebar) | `ctxshare transfer agy --project PROJECT --to claude` |
| One Antigravity conversation in Claude | `ctxshare transfer agy SESSION --to claude` |
| Any session continued in another tool | `ctxshare transfer FROM SESSION --to TO` |
| The same, under a shared name | add `--name NAME` |
| Only Claude Code, not the Claude app sidebar | add `--no-desktop` |
| A session as a file to carry elsewhere | `ctxshare export TOOL SESSION -o FILE` (`.ctx.json`, or `.md` for Markdown) |
| Load such a file | `ctxshare import FILE --to TOOL` |
| Tie existing sessions together | `ctxshare name add NAME --link TOOL SESSION [--link TOOL SESSION ...]` or `ctxshare name link NAME TOOL SESSION` |
| How to reopen a context in each tool | `ctxshare resume NAME` |

Notes:

- PROJECT is the project's name, id or folder, as `ctxshare projects` shows it. Importing a project again
  skips the conversations already imported, so it is safe to repeat. A project without a folder on this
  machine needs `--cwd DIR`: ask the user which folder.
- Imports into Claude Code and Codex only write new session files; nothing existing is changed.
- `--to agy` opens the Antigravity Manager and sends the handoff prompt in it automatically: tell the user
  that first and go ahead only when they agree.
- Do not run `ctxshare open` or `resume --exec` yourself: they start an interactive agent in the
  terminal. Give the user the command to run instead (`ctxshare open KEY [TOOL]`).
- Imported sessions are a text replay: Antigravity tool calls are not carried, only prompts, replies and
  artifacts. Say so when it matters.

## 4. Report

After an import, tell the user in a few lines:

- what was imported (titles, how many) and into which tool;
- for Claude, that the sessions are in the Claude app under Code, grouped by the project folder,
  and the `claude --resume <id>` command printed by ctxshare (quit and reopen the app if it was
  already open and the sessions do not show up);
- the shared name, if one was set, and `ctxshare name show NAME` to see them all.

If a command fails, show its error message and what you will try next; do not retry blindly.
