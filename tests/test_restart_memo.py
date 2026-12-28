"""A daemon start reuses what the previous process already read."""
import copy
import datetime as dt
import json
import os
import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_home_discovery import HomeDiscoveryTestCase, UUID_A, UUID_B, agentcat


def usage_line(key, tokens):
    return json.dumps({
        "type": "assistant", "requestId": key, "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "message": {"id": key, "model": "claude-sonnet", "usage": {"input_tokens": tokens, "output_tokens": 0}},
    }) + "\n"


class RestartMemoTests(HomeDiscoveryTestCase):
    def restart(self):
        """Forget everything a new process would not have in memory."""
        agentcat._READ_MEMOS_LOADED.clear()
        agentcat._READ_MEMOS_UNSAVED.clear()
        agentcat._CLAUDE_SOURCE_FILE_MEMO.clear()
        agentcat._ANTIGRAVITY_DB_MEMO.clear()
        agentcat._CODEX_CURSOR_CACHE = None
        agentcat._CODEX_FILE_IDENTITY_CACHE_HOME = None
        agentcat._CODEX_FILE_PATHS = []
        agentcat._HOME_CANDIDATES_KEY = None
        agentcat._HOME_CANDIDATES_SCOPE = None
        agentcat._HOME_CANDIDATES_SCANNED = False
        agentcat._HOME_CANDIDATES_VALUE = {}

    def setUp(self):
        super().setUp()
        self.restart()
        self.addCleanup(self.restart)

    def claude_total(self):
        """(tokens, names of the journals that were opened)"""
        opened = []
        real = agentcat._read_claude_journal_tokens

        def spy(path, offset):
            opened.append(path.name)
            return real(path, offset)

        with patch.object(agentcat, "_read_claude_journal_tokens", side_effect=spy):
            return agentcat.claude_usage_by_source()["bySurface"].get("cli", 0), opened

    def journal(self, name, *tokens):
        path = agentcat.CLAUDE_PROJECTS_DIR / "project" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(usage_line(f"{name}{i}", n) for i, n in enumerate(tokens)))
        return path

    def test_claude_journals_are_not_read_again_after_a_restart(self):
        self.journal("idle.jsonl", 5, 6)
        active = self.journal("active.jsonl", 10)
        self.assertEqual(self.claude_total(), (21, ["active.jsonl", "idle.jsonl"]))
        self.restart()
        self.assertEqual(self.claude_total(), (21, []))
        # What was appended while no daemon ran is still counted.
        with active.open("a") as handle:
            handle.write(usage_line("later", 100))
        self.restart()
        self.assertEqual(self.claude_total(), (121, ["active.jsonl"]))
        # So is a journal rewritten under the same name.
        self.journal("active.jsonl", 1)
        self.restart()
        self.assertEqual(self.claude_total(), (12, ["active.jsonl"]))

    def test_an_unusable_memo_is_ignored(self):
        path = self.journal("one.jsonl", 7)
        self.assertEqual(self.claude_total()[0], 7)
        good = json.loads(agentcat.CLAUDE_SOURCE_MEMO_FILE.read_text())
        entry = good["files"][str(path)]
        wrong = copy.deepcopy(good)
        wrong["version"] = agentcat.READ_MEMO_VERSION + 1
        broken = {**good, "files": {str(path): [*entry[:4], "7", 0]}}
        for text in ("{", "[]", json.dumps(wrong), json.dumps(broken), json.dumps({**good, "files": {str(path): None}})):
            with self.subTest(text=text[:40]):
                agentcat.CLAUDE_SOURCE_MEMO_FILE.write_text(text)
                self.restart()
                self.assertEqual(self.claude_total(), (7, ["one.jsonl"]))

    def test_an_unfinished_folder_scan_keeps_the_other_homes_in_the_memo(self):
        self.journal("one.jsonl", 7)
        other = self._claude_journal(agentcat.HOME / ".claude-2", UUID_B)
        agentcat.claude_usage_by_source()
        self.assertIn(str(other), json.loads(agentcat.CLAUDE_SOURCE_MEMO_FILE.read_text())["files"])
        self.restart()
        self.journal("two.jsonl", 1)
        os.utime(agentcat.CLAUDE_SOURCE_MEMO_FILE, (1, 1))  # due for a save
        with patch.object(agentcat, "_scan_provider_homes", side_effect=agentcat.home_signatures.DiscoveryTimeout()):
            agentcat.claude_usage_by_source()
        saved = json.loads(agentcat.CLAUDE_SOURCE_MEMO_FILE.read_text())["files"]
        self.assertIn(str(other), saved)
        self.assertEqual(len(saved), 3)

    def test_the_memo_is_written_at_most_hourly(self):
        active = self.journal("active.jsonl", 1)
        self.claude_total()
        first = agentcat.CLAUDE_SOURCE_MEMO_FILE.stat().st_mtime_ns
        with active.open("a") as handle:
            handle.write(usage_line("a", 1))
        self.claude_total()
        self.assertEqual(agentcat.CLAUDE_SOURCE_MEMO_FILE.stat().st_mtime_ns, first)
        # The change is not forgotten: the next due save has it, though nothing is new by then.
        os.utime(agentcat.CLAUDE_SOURCE_MEMO_FILE, (1, 1))
        self.claude_total()
        self.assertEqual(json.loads(agentcat.CLAUDE_SOURCE_MEMO_FILE.read_text())["files"][str(active)][4], 2)

    def test_antigravity_databases_are_not_opened_again_after_a_restart(self):
        folder = agentcat.ANTIGRAVITY_CLI_DIR / "conversations"
        folder.mkdir(parents=True)
        database = folder / "one.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("create table gen_metadata (data blob)")
            connection.execute("insert into gen_metadata(data) values (?)", (b"x",))
            connection.commit()
        when = dt.datetime.now(dt.timezone.utc)
        parsed = ("gemini", when, {"inputTokens": 30, "outputTokens": 4})
        with patch.object(agentcat, "_antigravity_gen_metrics", return_value=parsed), \
                patch.object(agentcat, "antigravity_read_gen_rows", wraps=agentcat.antigravity_read_gen_rows) as read:
            first = agentcat.antigravity_sqlite_usage()
            self.assertEqual(read.call_count, 1)
            self.restart()
            self.assertEqual(agentcat.antigravity_sqlite_usage(), first)
            self.assertEqual(read.call_count, 1)
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("insert into gen_metadata(data) values (?)", (b"y" * 9000,))
                connection.commit()
            self.restart()
            self.assertEqual(agentcat.antigravity_sqlite_usage()["events"], 2)
            self.assertEqual(read.call_count, 2)

    def test_an_unfinished_folder_scan_does_not_reread_codex(self):
        self._codex_session(agentcat.HOME / ".codex", UUID_A)
        second = self._codex_session(agentcat.HOME / ".codex-2", UUID_B)
        before = agentcat.codex_sessions_snapshot()
        agentcat.save_codex_sessions_cursor(agentcat.load_codex_sessions_cursor())
        rebuilt = copy.deepcopy(agentcat.load_codex_sessions_cursor()["lastRebuildAt"])
        self.assertEqual(len(rebuilt), 2)
        homes = dict(agentcat.load_codex_sessions_cursor()["usagePaths"])
        self.assertEqual(len(set(homes.values())), 2)
        # While the scan is unfinished only a copy in the default home is seen.
        copy_of_second = agentcat.HOME / ".codex" / second.relative_to(agentcat.HOME / ".codex-2")
        copy_of_second.parent.mkdir(parents=True, exist_ok=True)
        copy_of_second.write_bytes(second.read_bytes())
        self.restart()
        with patch.object(agentcat, "_scan_provider_homes", side_effect=agentcat.home_signatures.DiscoveryTimeout()):
            unfinished = agentcat.codex_sessions_snapshot()
        self.assertEqual(agentcat.load_codex_sessions_cursor()["usagePaths"], homes)
        copy_of_second.unlink()
        self.assertEqual(unfinished["tokens"], before["tokens"])
        self.assertNotIn("pendingReconcile", unfinished)
        agentcat._HOME_CANDIDATES_KEY = None  # the retry finishes
        finished = agentcat.codex_sessions_snapshot()
        self.assertEqual(finished["tokens"], before["tokens"])
        self.assertNotIn("pendingReconcile", finished)
        self.assertEqual(agentcat.load_codex_sessions_cursor()["lastRebuildAt"], rebuilt)
        # A home that is really gone still counts as a change.
        second.unlink()
        for folder in sorted((agentcat.HOME / ".codex-2").rglob("*"), reverse=True):
            folder.rmdir() if folder.is_dir() else folder.unlink()
        (agentcat.HOME / ".codex-2").rmdir()
        agentcat._HOME_CANDIDATES_KEY = None
        agentcat.codex_sessions_snapshot()
        self.assertNotEqual(agentcat.load_codex_sessions_cursor()["lastRebuildAt"], rebuilt)
