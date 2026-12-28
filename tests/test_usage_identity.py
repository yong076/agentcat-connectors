"""Cross-device usage identity (TRA-189): copied logs are never summed twice."""
import datetime as dt
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

from tests.sandbox import redirect_module_paths, restore_module_paths

ROOT = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("agentcat_usage_identity_test", str(ROOT / "bin" / "agentcat"))
SPEC = importlib.util.spec_from_loader("agentcat_usage_identity_test", LOADER)
agentcat = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(agentcat)
identity = agentcat.usage_identity

SESSION = "019f0000-0000-7000-8000-000000000001"
OTHER = "019f0000-0000-7000-8000-000000000002"
SECRET = "SECRET-CONVERSATION-TEXT"
CLAUDE_TOTAL = 165  # 100 in + 50 out + 10 cache read + 5 cache write
CODEX_TOTAL = 330  # two turns of 100 input (40 cached) + 10 output, then 100 + 10


def claude_line(request="req_1", message="msg_1", session=SESSION, output=50, stamp="2026-12-28T01:00:00Z"):
    obj = {"timestamp": stamp, "sessionId": session, "cwd": "/Users/someone/private",
           "message": {"model": "claude-test", "content": SECRET,
                       "usage": {"input_tokens": 100, "output_tokens": output,
                                 "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5}}}
    if request:
        obj["requestId"] = request
    if message:
        obj["message"]["id"] = message
    return obj


def codex_lines(session=SESSION):
    def usage(input_tokens, cached, output):
        return {"input_tokens": input_tokens, "cached_input_tokens": cached, "output_tokens": output}

    def count(second, total):
        return {"timestamp": f"2026-12-28T01:00:0{second}Z", "type": "event_msg",
                "payload": {"type": "token_count",
                            "info": {"last_token_usage": usage(100, 40, 10), "total_token_usage": total}}}

    return [
        {"type": "session_meta", "payload": {"id": session}},
        {"type": "turn_context", "payload": {"model": "gpt-test"}},
        count(1, usage(100, 40, 10)),
        count(1, usage(100, 40, 10)),  # repeated event
        count(2, usage(200, 80, 20)),
        count(3, usage(300, 120, 30)),
    ]


class UsageIdentityCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, state = root / "home", root / "state"
        self.home.mkdir()
        state.mkdir()
        self.old_paths = redirect_module_paths(agentcat, self.home, state)
        self.env = patch.dict(os.environ, {"HOME": str(self.home), "AGENTCAT_HOME": str(state)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        restore_module_paths(agentcat, self.old_paths)
        self.tmp.cleanup()

    def write(self, relative: str, lines) -> Path:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return path

    def records(self, provider, path, machine):
        return agentcat.usage_identity_records(provider, path, machine)


class CrossDeviceTests(UsageIdentityCase):
    def test_claude_log_copied_to_another_machine_counts_once(self) -> None:
        path = self.write(f"a/{SESSION}.jsonl", [claude_line()])
        merged = identity.merge(self.records("claude", path, "laptop") + self.records("claude", path, "studio"))
        self.assertEqual(merged["tokens"]["total"], CLAUDE_TOTAL)
        self.assertEqual(merged["coverage"]["duplicatesRemoved"], 1)
        self.assertEqual(len(merged["coverage"]["machines"]), 2)

    def test_codex_rollout_copied_and_renamed_counts_once(self) -> None:
        path = self.write(f"a/rollout-{SESSION}.jsonl", codex_lines())
        copy = self.home / "b" / "restored-backup.jsonl"  # no UUID in the name
        copy.parent.mkdir()
        shutil.copy(path, copy)
        merged = identity.merge(self.records("codex", path, "laptop") + self.records("codex", copy, "studio"))
        self.assertEqual(merged["tokens"]["total"], CODEX_TOTAL)
        self.assertEqual(merged["coverage"]["recordsCounted"], 3)
        self.assertEqual(merged["coverage"]["duplicatesRemoved"], 3)

    def test_stale_truncated_copy_adds_nothing(self) -> None:
        full = self.write(f"a/rollout-{SESSION}.jsonl", codex_lines())
        stale = self.write(f"b/rollout-{SESSION}.jsonl", codex_lines()[:-1])
        merged = identity.merge(self.records("codex", stale, "studio") + self.records("codex", full, "laptop"))
        self.assertEqual(merged["tokens"]["total"], CODEX_TOTAL)

    def test_resumed_claude_history_under_a_new_session_counts_once(self) -> None:
        first = self.write(f"a/{SESSION}.jsonl", [claude_line()])
        resumed = self.write(f"a/{OTHER}.jsonl", [claude_line(session=OTHER)])
        merged = identity.merge(self.records("claude", first, "laptop") + self.records("claude", resumed, "laptop"))
        self.assertEqual(merged["tokens"]["total"], CLAUDE_TOTAL)

    def test_streaming_snapshot_keeps_the_larger_count_in_any_order(self) -> None:
        early = self.records("claude", self.write("a.jsonl", [claude_line(output=1)]), "studio")
        final = self.records("claude", self.write("b.jsonl", [claude_line()]), "laptop")
        self.assertEqual(identity.merge(early + final), identity.merge(final + early))
        self.assertEqual(identity.merge(early + final)["tokens"]["total"], CLAUDE_TOTAL)

    def test_different_messages_with_equal_counts_are_both_summed(self) -> None:
        path = self.write("a.jsonl", [claude_line(), claude_line(request="req_2", message="msg_2")])
        self.assertEqual(identity.merge(self.records("claude", path, "laptop"))["tokens"]["total"], 2 * CLAUDE_TOTAL)

    def test_equal_codex_counts_in_two_sessions_are_both_summed(self) -> None:
        one = self.write(f"rollout-{SESSION}.jsonl", codex_lines())
        two = self.write(f"rollout-{OTHER}.jsonl", codex_lines(OTHER))
        merged = identity.merge(self.records("codex", one, "laptop") + self.records("codex", two, "laptop"))
        self.assertEqual(merged["tokens"]["total"], 2 * CODEX_TOTAL)

    def test_line_without_provider_id_is_fingerprinted(self) -> None:
        line = claude_line(request=None, message=None)
        path = self.write("a.jsonl", [line, line])
        records = self.records("claude", path, "laptop")
        self.assertEqual({r["identityBasis"] for r in records}, {"fingerprint"})
        self.assertEqual(identity.merge(records)["tokens"]["total"], CLAUDE_TOTAL)

    def test_record_that_cannot_be_identified_is_reported_not_summed(self) -> None:
        line = claude_line(request=None, message=None, session=None, stamp=None)
        merged = identity.merge(self.records("claude", self.write("a.jsonl", [line]), "laptop"))
        self.assertEqual(merged["tokens"]["total"], 0)
        self.assertEqual(merged["coverage"]["unverifiableExcluded"], 1)

    def test_output_has_no_raw_text_or_ids_and_no_billed_amount(self) -> None:
        path = self.write(f"{SESSION}.jsonl", [claude_line()])
        records = self.records("claude", path, "my-laptop.local")
        merged = identity.merge(records)
        dumped = json.dumps([records, merged])
        for raw in (SECRET, SESSION, "req_1", "msg_1", "my-laptop", "/Users/"):
            self.assertNotIn(raw, dumped)
        self.assertIsNone(merged["billedAmount"])
        self.assertEqual(merged["billedAmountStatus"], "not_measured")
        coverage = merged["coverage"]["machines"][0]
        self.assertEqual(coverage["providers"], ["claude"])
        self.assertEqual(coverage["sources"], ["claude-journal"])
        self.assertTrue(coverage["from"] and coverage["to"])

    def test_unknown_schema_and_provider_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            identity.merge([{"schema": "something/v0"}])
        with self.assertRaises(ValueError):
            self.records("gemini", self.write("a.jsonl", []), "laptop")


class LocalScanCopyTests(UsageIdentityCase):
    """The dedupe that already exists inside one machine, on the same fixtures."""

    def test_claude_journal_copied_inside_one_home_counts_once(self) -> None:
        self.write(f".claude/projects/p/{SESSION}.jsonl", [claude_line()])
        self.write(f".claude/projects/q/{SESSION}.jsonl", [claude_line()])
        cursor = {}
        agentcat.scan_claude_journal(cursor)
        self.assertEqual(sum(cursor["totals"].values()), CLAUDE_TOTAL)

    def test_codex_rollout_moved_to_archive_counts_once(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        lines = [dict(line, timestamp=now) for line in codex_lines()]
        self.write(f".codex/sessions/2026/12/28/rollout-{SESSION}.jsonl", lines)
        self.write(f".codex/archived_sessions/rollout-{SESSION}.jsonl", lines)
        snapshot = agentcat.codex_sessions_snapshot()
        self.assertEqual(sum(snapshot["dailyTokens"].values()), CODEX_TOTAL)


if __name__ == "__main__":
    unittest.main()
