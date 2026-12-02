import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout
from pathlib import Path

from ctxshare import cli
from ctxshare.adapters import antigravity, claude, claude_desktop, codex
from ctxshare.adapters.base import NotFound
from ctxshare.model import Context, Message
from ctxshare.registry import Registry
from ctxshare.render import Budget, build_turns


def write_jsonl(path: Path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def claude_fixture(root: Path, cwd: str) -> str:
    sid = "11111111-2222-3333-4444-555555555555"
    base = {"sessionId": sid, "cwd": cwd, "isSidechain": False}
    recs = [
        {"type": "permission-mode", "permissionMode": "default", "sessionId": sid},
        {**base, "type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-01-01T00:00:00Z",
         "message": {"role": "user", "content": "fix the login bug<system-reminder>noise</system-reminder>"}},
        {**base, "type": "user", "uuid": "m1", "parentUuid": "u1", "isMeta": True,
         "message": {"role": "user", "content": "meta stuff"}},
        # assistant reply streamed as two records with the same message id
        {**base, "type": "assistant", "uuid": "a1", "parentUuid": "m1",
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-x",
                     "content": [{"type": "text", "text": "Looking at auth.py."}]}},
        {**base, "type": "assistant", "uuid": "a2", "parentUuid": "a1",
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-x",
                     "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file": "auth.py"}}]}},
        {**base, "type": "user", "uuid": "r1", "parentUuid": "a2",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "def login(): ..."}]}},
        # abandoned branch (user rewound from here)
        {**base, "type": "assistant", "uuid": "x1", "parentUuid": "r1",
         "message": {"id": "msg_x", "role": "assistant", "content": [{"type": "text", "text": "ABANDONED BRANCH"}]}},
        {**base, "type": "assistant", "uuid": "a3", "parentUuid": "r1",
         "message": {"id": "msg_2", "role": "assistant", "content": [{"type": "text", "text": "The bug is a missing await."}]}},
        {"type": "custom-title", "customTitle": "Login bug", "sessionId": sid},
    ]
    write_jsonl(root / "projects" / claude.slug(cwd) / f"{sid}.jsonl", recs)
    return sid


def codex_fixture(root: Path, cwd: str) -> str:
    tid = "019a0000-0000-7000-8000-000000000001"

    def item(t, p):
        return {"timestamp": "2026-02-01T10:00:00Z", "type": t, "payload": p}

    recs = [
        item("session_meta", {"id": tid, "cwd": cwd, "timestamp": "2026-02-01T10:00:00Z"}),
        item("response_item", {"type": "message", "role": "user",
                               "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}),
        item("turn_context", {"model": "gpt-x"}),
        item("event_msg", {"type": "user_message", "message": "add a health endpoint"}),
        item("response_item", {"type": "message", "role": "user",
                               "content": [{"type": "input_text", "text": "add a health endpoint"}]}),
        item("response_item", {"type": "function_call", "name": "exec_command", "call_id": "c1",
                               "arguments": json.dumps({"cmd": "ls"})}),
        item("response_item", {"type": "function_call_output", "call_id": "c1", "output": "main.go"}),
        item("response_item", {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "Added GET /health in main.go."}]}),
    ]
    write_jsonl(root / "sessions" / "2026" / "02" / "01" / f"rollout-2026-02-01T10-00-00-{tid}.jsonl", recs)
    with open(root / "session_index.jsonl", "w") as fh:
        fh.write(json.dumps({"id": tid, "thread_name": "Health endpoint"}) + "\n")
    return tid


def pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb_str(field: int, data: bytes) -> bytes:
    return pb_varint(field << 3 | 2) + pb_varint(len(data)) + data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.claude_root, self.codex_root, self.agy_root = t / "claude", t / "codex", t / "agy"
        self.ws = t / "ws"
        self.home = t / "home"
        self.desktop_root = t / "desktop"
        for d in (self.claude_root, self.codex_root, self.agy_root, self.ws, self.home, self.desktop_root):
            d.mkdir()
        self.env = {
            "CTXSHARE_CLAUDE_DESKTOP_DIR": str(self.desktop_root),
            "CTXSHARE_CLAUDE_DIR": str(self.claude_root),
            "CTXSHARE_CODEX_DIR": str(self.codex_root),
            "CTXSHARE_ANTIGRAVITY_DIR": str(self.agy_root),
            "CTXSHARE_HOME": str(self.home),
        }
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()


class ClaudeTests(Base):
    def test_load_follows_live_branch_and_cleans(self):
        sid = claude_fixture(self.claude_root, str(self.ws))
        ctx = claude.load(sid[:8])
        self.assertEqual(ctx.title, "Login bug")
        texts = [m.text for m in ctx.messages]
        self.assertEqual(texts[0], "fix the login bug")
        self.assertNotIn("ABANDONED BRANCH", texts)
        self.assertNotIn("meta stuff", texts)
        kinds = [(m.role, m.kind) for m in ctx.messages]
        self.assertEqual(
            kinds,
            [("user", "text"), ("assistant", "text"), ("assistant", "tool_call"),
             ("user", "tool_result"), ("assistant", "text")],
        )
        self.assertEqual(ctx.messages[3].tool_name, "Read")

    def test_latest_prefers_current_directory(self):
        claude_fixture(self.claude_root, str(self.ws))
        claude_fixture(self.claude_root, "/elsewhere")
        self.assertEqual(claude.load("latest", cwd=str(self.ws)).cwd, str(self.ws))


class CodexTests(Base):
    def test_load_skips_injected_context(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        ctx = codex.load(tid)
        self.assertEqual(ctx.title, "Health endpoint")
        self.assertEqual(ctx.model, "gpt-x")
        users = [m.text for m in ctx.user_prompts()]
        self.assertEqual(users, ["add a health endpoint"])
        self.assertEqual(ctx.messages[1].tool_name, "exec_command")
        self.assertEqual(ctx.messages[2].text, "main.go")

    def test_reads_zstd_compressed_rollouts(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("needs Python 3.14+ compression.zstd")
        tid = codex_fixture(self.codex_root, str(self.ws))
        [plain] = list(self.codex_root.rglob("rollout-*.jsonl"))
        Path(str(plain) + ".zst").write_bytes(zstd.compress(plain.read_bytes()))
        self.assertEqual(len(codex.list_sessions()), 1)  # .jsonl and .jsonl.zst: one session
        plain.unlink()
        [s] = codex.list_sessions()
        self.assertTrue(s.path.endswith(".jsonl.zst"))
        self.assertEqual(codex.load(tid).user_prompts()[0].text, "add a health endpoint")
        (self.codex_root / "sessions" / "rollout-2026-01-01T00-00-00-broken.jsonl.zst").write_bytes(b"not zstd")
        self.assertEqual(len(codex.list_sessions()), 1)

    def test_register_thread_fills_required_columns(self):
        db = self.codex_root / "state_5.sqlite"
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,"
            " updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL, cwd TEXT NOT NULL,"
            " title TEXT NOT NULL, sandbox_policy TEXT NOT NULL, approval_mode TEXT NOT NULL,"
            " preview TEXT NOT NULL DEFAULT '')"
        )
        con.execute("INSERT INTO threads VALUES ('old','p',1,1,'cli','openai','/','t','{}','never','')")
        con.commit()
        con.close()
        res = codex.write(Context("claude", "abc", messages=[Message("user", "hi")]), str(self.ws), Budget())
        self.assertIn("state db", res["index"])
        con = sqlite3.connect(db)
        row = con.execute("SELECT approval_mode, preview FROM threads WHERE id=?", (res["id"],)).fetchone()
        con.close()
        self.assertEqual(row, ("never", "[claude] abc"))


class RoundTripTests(Base):
    def test_codex_to_claude_to_codex(self):
        codex_fixture(self.codex_root, str(self.ws))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["transfer", "codex", "latest", "--to", "claude", "--cwd", str(self.ws)]), 0)
        self.assertIn("claude --resume", out.getvalue())

        imported = claude.load("latest", cwd=str(self.ws)).strip_reimport()
        self.assertEqual(imported.title, "Health endpoint")
        first = imported.messages[0].text
        self.assertTrue(first.startswith("add a health endpoint"), first)
        self.assertIn("Added GET /health", imported.messages[-1].text)

        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.main(["transfer", "claude", "latest", "--to", "codex", "--cwd", str(self.ws), "--no-index"]), 0
            )
        back = sorted(codex.list_sessions(), key=lambda s: s.path)[-1]
        ctx = codex.load(back.id).strip_reimport()
        self.assertEqual(ctx.messages[0].text.count("[ctxshare]"), 0)
        self.assertTrue(ctx.messages[0].text.startswith("add a health endpoint"))

    def test_export_bundle_then_import(self):
        sid = claude_fixture(self.claude_root, str(self.ws))
        bundle = self.ws / "b.ctx.json"
        with redirect_stdout(io.StringIO()):
            cli.main(["export", "claude", sid, "-o", str(bundle)])
            cli.main(["import", str(bundle), "--to", "codex", "--no-index"])
        data = json.loads(bundle.read_text())
        self.assertEqual(data["schema"], "ctxshare/v1")
        self.assertEqual(len(codex.list_sessions()), 1)


class AntigravityTests(Base):
    def test_titles_from_protobuf_and_artifacts(self):
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        entry = pb_str(1, cid.encode()) + pb_str(2, b"Fix Redis Bug") + pb_str(
            3, pb_str(1, b"file:///Users/me/proj%20x")
        )
        (self.agy_root / "agyhub_summaries_proto.pb").write_bytes(pb_str(1, entry))
        brain = self.agy_root / "brain" / cid
        brain.mkdir(parents=True)
        (brain / "task.md").write_text("# Task\n- [x] step one\n")
        (brain / "task.md.resolved").write_text("ignored")
        (brain / "task.md.metadata.json").write_text(
            json.dumps({"artifactType": "ARTIFACT_TYPE_TASK", "summary": "task list", "updatedAt": "2026-03-01T00:00:00Z"})
        )
        [s] = antigravity.list_sessions()
        self.assertEqual((s.title, s.cwd), ("Fix Redis Bug", "/Users/me/proj x"))
        ctx = antigravity.load(cid[:6])
        self.assertEqual([a.name for a in ctx.artifacts], ["task.md"])
        self.assertEqual(ctx.artifacts[0].kind, "task")

        res = antigravity.write(ctx, str(self.ws), Budget())
        text = Path(res["path"]).read_text()
        self.assertIn("step one", text)
        self.assertIn(".ctxshare/", res["prompt"])

        # artifacts must also reach a native import, not only the handoff file
        res = claude.write(ctx, str(self.ws), Budget())
        self.assertIn("step one", Path(res["path"]).read_text())


def agy_db_fixture(root: Path, ws: str, project_id: str = "pppppppp-0000-0000-0000-000000000001"):
    """conversation_summaries.db as the Manager keeps it: two conversations in one visual
    project (one split in two index chunks), a subagent conversation and one outside any project."""
    con = sqlite3.connect(root / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text NOT NULL DEFAULT '', "
        "last_modified_time datetime NOT NULL, workspace_uris text NOT NULL, project_id text NOT NULL DEFAULT '', "
        "parent_conversation_id text NOT NULL DEFAULT '')"
    )
    con.execute(
        "CREATE TABLE conversations_fts_content (id INTEGER PRIMARY KEY, c0, c1, c2, c3, c4, c5, c6, c7, "
        "c8, c9, c10, c11, c12, c13, c14)"
    )
    uri = json.dumps([Path(ws).as_uri()])
    convs = {
        "c1111111-0000-0000-0000-000000000001": ("Plan the API", "2026-04-01 10:00:00.1+00:00", project_id, ""),
        "c2222222-0000-0000-0000-000000000002": ("Fix the login", "2026-04-02 10:00:00.1+00:00", project_id, ""),
        "c3333333-0000-0000-0000-000000000003": ("helper", "2026-04-02 11:00:00.1+00:00", project_id,
                                                 "c2222222-0000-0000-0000-000000000002"),
        "c4444444-0000-0000-0000-000000000004": ("Loose chat", "2026-04-03 10:00:00.1+00:00", "outside-of-project", ""),
    }
    for cid, (title, mtime, pid, parent) in convs.items():
        con.execute("INSERT INTO conversation_summaries VALUES (?, '', ?, ?, ?, ?)", (cid, mtime, uri, pid, parent))
        con.execute(
            "INSERT INTO conversations_fts_content (c0, c1, c10, c11, c12, c13, c14) VALUES (?, -1, ?, 'ws', ?, '', '')",
            (cid, title, "my project" if pid == project_id else ""),
        )

    def chunk(cid, index, users, agents):
        def body(parts):
            raw, marks = b"", []
            for step, text in parts:
                marks.append([step, len(raw)])
                raw += (text + "\n").encode()
            return raw.decode(), json.dumps(marks).encode()  # offsets are stored as a blob

        ub, uo = body(users)
        ab, ao = body(agents)
        con.execute(
            "INSERT INTO conversations_fts_content (c0, c1, c8, c9, c13, c14) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, index, uo, ao, ub, ab),
        )

    first = "c1111111-0000-0000-0000-000000000001"
    # multi-byte text before later offsets: offsets are bytes, not characters
    chunk(first, 0, [(0, "Crie a API de usuários ção"), (6, "e a paginação?")],
          [(2, ""), (4, "Criei GET /users."), (8, "Paginação feita.")])
    chunk(first, 1, [(10, "obrigado")], [(12, "De nada.")])
    chunk("c2222222-0000-0000-0000-000000000002", 0, [(0, "fix the login")], [(3, "Fixed the missing await.")])
    chunk("c4444444-0000-0000-0000-000000000004", 0, [(0, "hi")], [(1, "hello")])
    con.commit()
    con.close()
    return project_id


def desktop_fixture(root: Path) -> Path:
    account, org = "acct-0001", "org-0001"
    (root / "config.json").write_text(json.dumps({"lastKnownAccountUuid": account}))
    d = root / "claude-code-sessions" / account / org
    d.mkdir(parents=True)
    (d / "deleted_old").write_text("1793800551755")
    return d


class AntigravityChatTests(Base):
    def setUp(self):
        super().setUp()
        self.pid = agy_db_fixture(self.agy_root, str(self.ws))

    def test_chat_turns_follow_steps_across_chunks(self):
        ctx = antigravity.load("c1111111")
        self.assertEqual(
            [(m.role, m.text) for m in ctx.messages],
            [("user", "Crie a API de usuários ção"), ("assistant", "Criei GET /users."),
             ("user", "e a paginação?"), ("assistant", "Paginação feita."),
             ("user", "obrigado"), ("assistant", "De nada.")],
        )
        self.assertEqual((ctx.title, ctx.cwd, ctx.project), ("Plan the API", str(self.ws), "my project"))
        self.assertIn("search index", " ".join(ctx.notes))

    def test_sessions_carry_project_and_skip_subagents(self):
        by_id = {s.id[:8]: s for s in antigravity.list_sessions()}
        self.assertEqual(sorted(by_id), ["c1111111", "c2222222", "c4444444"])
        self.assertEqual(by_id["c1111111"].project_id, self.pid)
        self.assertEqual(by_id["c2222222"].updated_at, "2026-04-02T10:00:00Z")
        self.assertIsNone(by_id["c4444444"].project_id)

    def test_projects_offline_and_lookup(self):
        [p] = antigravity.list_projects(api=False)
        self.assertEqual((p["id"], p["name"], p["folder"]), (self.pid, "my project", str(self.ws)))
        self.assertEqual([s.id[:8] for s in p["sessions"]], ["c2222222", "c1111111"])
        for key in ("my project", "MY PROJECT", self.pid[:6], str(self.ws)):
            self.assertEqual(antigravity.find_project(key, api=False)["id"], self.pid)
        with self.assertRaises(NotFound):
            antigravity.find_project("nope", api=False)

    def test_project_to_claude_lists_project_and_conversations_in_desktop(self):
        sessions_dir = desktop_fixture(self.desktop_root)
        code, out = run_cli("transfer", "agy", "--project", "my project", "--to", "claude")
        self.assertEqual(code, 0, out)
        self.assertIn("2 imported", out)

        # Claude Code: one resumable transcript per conversation, in the project's folder
        cc = {s.title: s for s in claude.list_sessions()}
        self.assertEqual(sorted(cc), ["[antigravity] Fix the login", "[antigravity] Plan the API"])
        ws = os.path.realpath(self.ws)
        self.assertTrue(all(s.cwd == ws for s in cc.values()))
        self.assertIn("Paginação feita.", Path(cc["[antigravity] Plan the API"].path).read_text())

        # Claude app: each one listed in the Code sidebar, grouped under the project folder
        records = [json.loads(p.read_text()) for p in sessions_dir.glob("local_*.json")]
        self.assertEqual(
            sorted((r["title"], r["cwd"], r["cliSessionId"]) for r in records),
            sorted((t, ws, s.id) for t, s in cc.items()),
        )
        self.assertTrue(all(r["sessionId"].startswith("local_") and not r["isArchived"] for r in records))
        self.assertEqual((sessions_dir / "deleted_old").read_text(), "1793800551755")

        # the project becomes a shared name holding every conversation in both tools
        reg = Registry()
        try:
            links = reg.links("my-project")
        finally:
            reg.close()
        self.assertEqual(sorted(l.tool for l in links), ["antigravity", "antigravity", "claude", "claude"])

        # running it again duplicates nothing
        code, out = run_cli("transfer", "agy", "--project", "my project", "--to", "claude")
        self.assertEqual(code, 0, out)
        self.assertIn("0 imported, 2 already there", out)
        self.assertEqual(len(claude.list_sessions()), 2)
        self.assertEqual(len(list(sessions_dir.glob("local_*.json"))), 2)

    def test_single_conversation_and_opt_out(self):
        sessions_dir = desktop_fixture(self.desktop_root)
        code, out = run_cli("transfer", "agy", "c2222222", "--to", "claude", "--no-desktop")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(sessions_dir.glob("local_*.json")), [])
        code, out = run_cli("transfer", "agy", "c1111111", "--to", "claude")
        self.assertIn("listed in the Claude app", out)
        self.assertEqual(len(list(sessions_dir.glob("local_*.json"))), 1)

    def test_without_desktop_app_only_claude_code(self):
        code, out = run_cli("transfer", "agy", "--project", self.pid[:8], "--to", "claude")
        self.assertEqual(code, 0, out)
        self.assertNotIn("desktop:", out)
        self.assertEqual(len(claude.list_sessions()), 2)
        self.assertIsNone(claude_desktop.sessions_dir())

    def test_project_to_codex(self):
        code, out = run_cli("transfer", "agy", "--project", "my project", "--to", "codex")
        self.assertEqual(code, 0, out)
        self.assertIn("2 imported", out)
        self.assertEqual(len(codex.list_sessions()), 2)
        code, out = run_cli("transfer", "agy", "--project", "my project", "--to", "codex")
        self.assertIn("0 imported, 2 already there", out)

    def test_deep_find_searches_antigravity_chat(self):
        code, out = run_cli("find", "paginação", "--deep")
        self.assertEqual(code, 0, out)
        self.assertIn("c1111111", out)
        self.assertIn("[content]", out)

    def test_pending_handoff_matched_by_prompt(self):
        from ctxshare import sync
        reg = Registry()
        try:
            reg.add_pending("p9", "antigravity", str(self.ws), str(self.ws / ".ctxshare" / "codex-019a0000.md"),
                            sync.known_ids("antigravity"))
            con = sqlite3.connect(self.agy_root / "conversation_summaries.db")
            uri = json.dumps([self.ws.as_uri()])
            for cid, prompt in (("d1111111-0000-0000-0000-000000000001", "something else"),
                                ("d2222222-0000-0000-0000-000000000002", "Read .ctxshare/codex-019a0000.md in full.")):
                con.execute("INSERT INTO conversation_summaries VALUES (?, 't', '2026-05-01 00:00:00+00:00', ?, '', '')",
                            (cid, uri))
                con.execute("INSERT INTO conversations_fts_content (c0, c1, c8, c9, c13, c14) VALUES (?, 0, ?, '[]', ?, '')",
                            (cid, json.dumps([[0, 0]]), prompt + "\n"))
            con.commit()
            con.close()
            [outcome] = sync.sync(reg, "p9")
            self.assertEqual(outcome.status, "linked")
            self.assertEqual(reg.resolve("p9", "antigravity").session_id, "d2222222-0000-0000-0000-000000000002")
        finally:
            reg.close()

    def test_projects_command(self):
        with mock.patch("ctxshare.adapters.antigravity._manager_connection", side_effect=RuntimeError("down")):
            code, out = run_cli("projects")
        self.assertEqual(code, 0, out)
        self.assertIn("my project", out)
        self.assertIn("2 conversations", out)


def run_cli(*argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.main(list(argv))
    return code, out.getvalue()


class RegistryTests(Base):
    def test_link_resolve_and_move(self):
        reg = Registry()
        self.addCleanup(reg.close)
        reg.link("proj-1", "codex", "c-1", "t")
        reg.link("proj-1", "claude", "a-1", "t")
        reg.link("proj-1", "claude", "a-2", "t")
        self.assertEqual(reg.resolve("proj-1", "claude").session_id, "a-2")
        self.assertEqual(reg.link("proj-2", "codex", "c-1"), "proj-1")  # a session has one name
        self.assertEqual(reg.name_of("codex", "c-1"), "proj-2")
        with self.assertRaises(NotFound):
            reg.resolve("proj-1", "codex")
        reg.rename("proj-1", "proj-x")
        self.assertEqual(reg.resolve("proj-x", "claude").session_id, "a-2")
        self.assertEqual(reg.remove_name("proj-x"), 2)
        self.assertEqual(reg.links(), [l for l in reg.links() if l.name == "proj-2"])
        with self.assertRaises(ValueError):
            reg.add_name("bad name!")

    def test_name_flow_across_tools(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        (self.agy_root / "brain" / cid).mkdir(parents=True)
        (self.agy_root / "brain" / cid / "task.md").write_text("# Task\n")

        code, out = run_cli("name", "add", "my-project-1", "--link", "codex", tid[:8], "--link", "agy", cid[:8])
        self.assertEqual(code, 0, out)

        # the name works wherever a SESSION is accepted, with or without '@'
        code, out = run_cli("show", "codex", "my-project-1")
        self.assertIn("add a health endpoint", out)
        code, out = run_cli("show", "agy", "@my-project-1")
        self.assertIn("# Task", out)

        # importing carries the name to the new session
        code, out = run_cli("transfer", "codex", "@my-project-1", "--to", "claude", "--cwd", str(self.ws))
        self.assertIn("name:      my-project-1 -> claude", out)
        reg = Registry()
        self.addCleanup(reg.close)
        link = reg.resolve("my-project-1", "claude")
        self.assertEqual((link.origin, link.source_id), ("import", tid))
        self.assertEqual(claude.load(link.session_id).user_prompts()[0].text.count("health endpoint"), 1)

        code, out = run_cli("resume", "my-project-1")
        self.assertIn(f"claude --resume {link.session_id}", out)
        self.assertIn(f"codex resume {tid}", out)
        self.assertIn("Antigravity", out)

        # a bundle remembers the name, so importing it elsewhere links again
        bundle = self.ws / "b.ctx.json"
        run_cli("export", "claude", "my-project-1", "-o", str(bundle))
        self.assertEqual(json.loads(bundle.read_text())["name"], "my-project-1")
        run_cli("import", str(bundle), "--to", "codex", "--no-index")
        self.assertNotEqual(reg.resolve("my-project-1", "codex").session_id, tid)

    def test_name_on_transfer_links_source_too(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        run_cli("transfer", "codex", tid, "--to", "claude", "--name", "novo")
        reg = Registry()
        self.addCleanup(reg.close)
        self.assertEqual(reg.name_of("codex", tid), "novo")
        self.assertEqual(len(reg.links("novo", "claude")), 1)


class PendingTests(Base):
    def test_antigravity_conversation_is_found_after_handoff(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        conv = self.agy_root / "conversations"
        conv.mkdir()
        (conv / "00000000-0000-4000-8000-000000000001.pb").write_bytes(b"old")

        code, out = run_cli("transfer", "codex", tid, "--to", "agy", "--name", "project-1")
        self.assertIn("pending", out)
        code, out = run_cli("name", "show", "project-1")
        self.assertIn("(pending)", out)
        self.assertIn("waiting for a conversation that reads .ctxshare/codex-", out)
        code, out = run_cli("resume", "project-1")
        self.assertIn("antigravity pending", out)

        # the user opens Antigravity and sends the prompt: a new conversation appears
        new_id = "00000000-0000-4000-8000-000000000002"
        (conv / f"{new_id}.pb").write_bytes(b"new")
        code, out = run_cli("name", "show", "project-1")
        self.assertIn(f"antigravity {new_id}", out)
        self.assertNotIn("(pending)", out)
        reg = Registry()
        self.addCleanup(reg.close)
        link = reg.resolve("project-1", "antigravity")
        self.assertEqual((link.origin, link.source_tool, link.source_id), ("import", "codex", tid))
        self.assertEqual(reg.pendings(), [])

    def test_ambiguous_then_picked_by_hand(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        conv = self.agy_root / "conversations"
        conv.mkdir()
        run_cli("transfer", "codex", tid, "--to", "agy", "--name", "p2")
        a, b = "00000000-0000-4000-8000-00000000000a", "00000000-0000-4000-8000-00000000000b"
        (conv / f"{a}.pb").write_bytes(b"x")
        (conv / f"{b}.pb").write_bytes(b"y")
        code, out = run_cli("name", "sync")
        self.assertIn("2 new antigravity conversations could be it", out)
        self.assertIn(f"ctxshare name link p2 antigravity {b}", out)
        run_cli("name", "link", "p2", "agy", b)
        reg = Registry()
        self.addCleanup(reg.close)
        self.assertEqual(reg.pendings(), [])
        self.assertEqual(reg.resolve("p2", "antigravity").session_id, b)

    def test_claude_handoff_matched_by_file_mention(self):
        tid = codex_fixture(self.codex_root, str(self.ws))
        code, out = run_cli("transfer", "codex", tid, "--to", "claude", "--handoff", "--name", "p3", "--cwd", str(self.ws))
        self.assertIn("pending", out)
        unrelated = claude_fixture(self.claude_root, str(self.ws))
        sid = "99999999-2222-3333-4444-555555555555"
        write_jsonl(
            self.claude_root / "projects" / claude.slug(str(self.ws)) / f"{sid}.jsonl",
            [{"type": "user", "uuid": "u", "parentUuid": None, "cwd": str(self.ws), "sessionId": sid,
              "message": {"role": "user", "content": f"Read .ctxshare/codex-{tid[:8]}.md in full."}}],
        )
        code, out = run_cli("resume", "p3", "claude")
        self.assertIn(f"claude --resume {sid}", out)
        self.assertNotIn(unrelated, out)


class FindTests(Base):
    def setUp(self):
        super().setUp()
        self.tid = codex_fixture(self.codex_root, str(self.ws))
        self.sid = claude_fixture(self.claude_root, str(self.ws))
        run_cli("transfer", "codex", self.tid, "--to", "claude", "--name", "project-1", "--cwd", str(self.ws))
        reg = Registry()
        self.imported = reg.resolve("project-1", "claude").session_id
        reg.close()

    def test_any_tool_id_finds_the_whole_name(self):
        for key in (self.tid, self.tid[:8], self.imported, "@project-1", "PROJECT"):
            code, out = run_cli("find", key)
            self.assertEqual(code, 0, key)
            self.assertTrue(out.startswith("project-1"), (key, out))
            self.assertIn(self.tid, out)
            self.assertIn(self.imported, out)
            self.assertNotIn(self.sid, out, key)  # unrelated session stays out

    def test_unnamed_matches_and_fields(self):
        code, out = run_cli("find", self.sid[:13])
        self.assertIn("without a shared name (1)", out)
        self.assertIn("[id]", out)
        code, out = run_cli("find", "login bug")
        self.assertIn(self.sid, out)
        self.assertIn("[title]", out)

    def test_source_and_deep_content(self):
        code, out = run_cli("find", "--json", self.tid)
        data = json.loads(out)
        imported = [h for h in data["names"][0]["sessions"] if h["session_id"] == self.imported][0]
        self.assertEqual(imported["matched"], ["source"])

        code, out = run_cli("find", "auth.py")
        self.assertEqual(code, 1)
        code, out = run_cli("find", "auth.py", "--deep")
        self.assertIn(self.sid, out)
        self.assertIn("[content]", out)


class OpenTests(Base):
    """`open` must never start a real agent in tests: execvp, subprocess and the TTY check are faked."""

    def setUp(self):
        super().setUp()
        self.execs, self.runs = [], []
        for target, fake in (
            ("ctxshare.cli.os.execvp", lambda b, a: self.execs.append((b, list(a), os.getcwd()))),
            ("ctxshare.cli.subprocess.run", lambda cmd, **kw: self.runs.append(cmd) or mock.Mock(returncode=0)),
            ("ctxshare.cli.shutil.which", lambda b: f"/bin/{b}"),
            ("ctxshare.cli._copy", lambda text: True),
        ):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        self.tid = codex_fixture(self.codex_root, str(self.ws))

    def tty(self, *argv):
        with mock.patch("ctxshare.cli._is_terminal", lambda: True):
            return run_cli(*argv)

    def test_print_never_launches(self):
        code, out = run_cli("open", self.tid[:8], "--print")
        self.assertEqual(out.strip(), f"cd {self.ws} && codex resume {self.tid}")
        code, out = run_cli("open", self.tid[:8], "claude", "--print")
        self.assertIn("would import", out)
        self.assertEqual((self.execs, self.runs), ([], []))
        self.assertEqual(claude.list_sessions(), [])

    def test_imports_into_missing_tool_then_starts_it(self):
        code, out = self.tty("open", self.tid[:8], "claude", "--name", "p1", "--", "--model", "opus")
        self.assertEqual(code, 0, out)
        [(binary, argv, cwd)] = self.execs
        reg = Registry()
        self.addCleanup(reg.close)
        new = reg.resolve("p1", "claude").session_id
        self.assertEqual((binary, argv), ("claude", ["claude", "--resume", new, "--model", "opus"]))
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(str(self.ws)))

        # second time the session exists: reuse it, no new import
        self.execs.clear()
        self.tty("open", "p1", "claude")
        self.assertEqual(self.execs[0][1][2], new)
        self.assertEqual(len(claude.list_sessions()), 1)

    def test_without_terminal_only_prints(self):
        code, out = run_cli("open", self.tid)  # stdout is a StringIO, not a terminal
        self.assertEqual(code, 3)
        self.assertIn(f"codex resume {self.tid}", out)
        self.assertEqual(self.execs, [])

    def test_antigravity_pending_opens_app_with_prompt(self):
        with mock.patch("ctxshare.cli.antigravity.open_manager", return_value=(["open", "antigravity://open?project=p"], "p")), \
             mock.patch("ctxshare.cli.antigravity.submit_manager_prompt", return_value=True):
            code, out = run_cli("transfer", "codex", self.tid, "--to", "agy", "--name", "p2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.runs, [["open", "antigravity://open?project=p"]])
        self.assertIn("Read .ctxshare/codex-", out)

    def test_antigravity_ide_opens_workspace_and_copies_prompt(self):
        with mock.patch("ctxshare.cli.antigravity.ide_command", return_value=["antigravity-ide", "--new-window", str(self.ws)]):
            code, out = run_cli("transfer", "codex", self.tid, "--to", "agy-ide", "--name", "p2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.runs, [["antigravity-ide", "--new-window", str(self.ws)]])
        self.assertIn("Antigravity IDE", out)

    def test_ambiguous_key_is_refused(self):
        codex_fixture(self.codex_root, "/other")  # same id twice would be odd; use titles instead
        claude_fixture(self.claude_root, str(self.ws))
        code, out = self.tty("open", "e")  # matches lots of things
        self.assertEqual(code, 1)
        self.assertEqual(self.execs, [])

    def test_codex_found_inside_app_bundle(self):
        app = Path(self.tmp.name) / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin"
        app.mkdir(parents=True)
        (app / "codex").write_text("#!/bin/sh\n")
        (app / "codex").chmod(0o755)
        with mock.patch("ctxshare.cli.shutil.which", lambda b: None), \
             mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
            self.tty("open", self.tid)
        self.assertEqual(self.execs[0][1], [str(app / "codex"), "resume", self.tid])

    def test_codex_import_keeps_header_out_of_first_prompt(self):
        sid = claude_fixture(self.claude_root, str(self.ws))
        run_cli("transfer", "claude", sid, "--to", "codex", "--no-index")
        path = [s for s in codex.list_sessions() if s.id != self.tid][0].path
        recs = [json.loads(l) for l in open(path)]
        roles = [r["payload"].get("role") for r in recs if r["type"] == "response_item"]
        self.assertEqual(roles[:2], ["developer", "user"])
        first_event = [r for r in recs if r["payload"].get("type") == "user_message"][0]
        self.assertTrue(first_event["payload"]["message"].startswith("fix the login bug"))

    def test_agent_args_only_for_open(self):
        with self.assertRaises(SystemExit):
            run_cli("list", "--", "--model", "x")


class BudgetTests(unittest.TestCase):
    def test_turns_alternate_and_fit(self):
        msgs = []
        for i in range(50):
            msgs += [Message("user", f"q{i} " + "x" * 100), Message("assistant", f"a{i} " + "y" * 100),
                     Message("user", "z" * 5000, kind="tool_result")]
        turns = build_turns(Context("codex", "id", messages=msgs), Budget(max_chars=3000, tool_chars=50))
        roles = [r for r, _ in turns]
        self.assertEqual(roles[0], "user")
        self.assertEqual(roles[-1], "assistant")
        self.assertTrue(all(a != b for a, b in zip(roles, roles[1:])))
        self.assertTrue(turns[0][1].startswith("q0"))
        self.assertIn("turns omitted", turns[0][1])
        self.assertIn("a49", turns[-1][1])
        self.assertLess(sum(len(t) for _, t in turns), 3500)


if __name__ == "__main__":
    unittest.main()
