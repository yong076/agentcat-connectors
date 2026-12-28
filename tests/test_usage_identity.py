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


def token_count(second, total=None, last=None, when=None):
    def usage(value):
        return {"input_tokens": value, "cached_input_tokens": 0, "output_tokens": 0}

    info = {}
    if total is not None:
        info["total_token_usage"] = usage(total)
    if last is not None:
        info["last_token_usage"] = usage(last)
    return {"timestamp": when or f"2026-12-28T01:00:0{second}Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": info}}


META = {"type": "session_meta", "payload": {"id": SESSION}}


class ReviewCounterexampleTests(UsageIdentityCase):
    def total(self, provider, *paths):
        records = []
        for index, path in enumerate(paths):
            records += self.records(provider, path, f"machine-{index}")
        return identity.merge(records)["tokens"]["total"]

    def test_copy_under_another_uuid_keeps_the_session_it_states(self) -> None:
        one = self.write(f"rollout-{SESSION}.jsonl", codex_lines())
        two = self.write(f"rollout-{OTHER}.jsonl", codex_lines())
        self.assertEqual(self.total("codex", one, two), CODEX_TOTAL)

    def test_copy_that_lost_its_head_does_not_restore_the_running_total(self) -> None:
        full = self.write("full.jsonl", [META, token_count(1, total=100), token_count(2, total=200)])
        tail = self.write("tail.jsonl", [META, token_count(2, total=200)])
        self.assertEqual(self.total("codex", full, tail), 200)
        self.assertEqual(self.total("codex", tail, full), 200)

    def test_fork_that_starts_its_counter_at_zero_keeps_its_first_turn(self) -> None:
        meta = {"type": "session_meta", "payload": {"id": SESSION, "forked_from_id": OTHER}}
        path = self.write("fork.jsonl", [meta, token_count(1, total=0), token_count(2, total=1200)])
        self.assertEqual(self.total("codex", path), 1200)

    def test_turns_without_a_running_total_are_not_folded_together(self) -> None:
        meta = {"type": "session_meta", "payload": {"id": SESSION, "forked_from_id": OTHER}}
        stamp = "2026-12-28T01:00:00Z"
        lines = [meta] + [token_count(0, last=value, when=stamp) for value in (10, 20, 20)]
        path = self.write("a.jsonl", lines)
        self.assertEqual(self.total("codex", path, self.write("b.jsonl", lines)), 50)

    def test_claude_lines_with_only_a_uuid_stay_distinct(self) -> None:
        lines = [dict(claude_line(request=None, message=None), uuid=value) for value in ("u1", "u2")]
        path = self.write("a.jsonl", lines)
        self.assertEqual(self.total("claude", path, self.write("b.jsonl", lines)), 2 * CLAUDE_TOTAL)

    def test_request_id_present_in_only_one_copy_still_matches(self) -> None:
        bare = self.write("a.jsonl", [claude_line(request=None)])
        full = self.write("b.jsonl", [claude_line()])
        other = self.write("c.jsonl", [claude_line(message=None)])
        self.assertEqual(self.total("claude", bare, full), CLAUDE_TOTAL)
        self.assertEqual(self.total("claude", bare, other, full), CLAUDE_TOTAL)
        records = [self.records("claude", path, "m") for path in (bare, other, full)]
        merged = identity.merge(records[0] + records[1] + records[2])
        self.assertEqual((merged["coverage"]["recordsCounted"], merged["coverage"]["duplicatesRemoved"]), (1, 2))

    def test_a_path_in_the_model_field_does_not_leave_the_record(self) -> None:
        line = claude_line()
        line["message"]["model"] = "/Users/private/model"
        record = self.records("claude", self.write("a.jsonl", [line]), "laptop")[0]
        self.assertEqual(record["model"], "unknown")

    def test_two_requests_sharing_a_message_id_are_both_summed(self) -> None:
        lines = [claude_line(request="r1"), claude_line(request="r2", output=100)]
        path = self.write("a.jsonl", lines + [claude_line(request=None)])
        self.assertEqual(self.total("claude", path), 2 * CLAUDE_TOTAL + 50)

    def test_copy_that_kept_only_the_line_uuid_still_matches(self) -> None:
        full = self.write("a.jsonl", [dict(claude_line(), uuid="u1")])
        bare = self.write("b.jsonl", [dict(claude_line(request=None, message=None), uuid="u1")])
        self.assertEqual(self.total("claude", full, bare), CLAUDE_TOTAL)
        self.assertEqual(self.total("claude", bare, full), CLAUDE_TOTAL)

    def test_baseline_built_from_turn_counts_does_not_outrank_the_full_log(self) -> None:
        full = self.write("full.jsonl", [META, token_count(1, total=100), token_count(2, last=10),
                                         token_count(3, total=200)])
        tail = self.write("tail.jsonl", [META, token_count(2, last=10), token_count(3, total=200)])
        self.assertEqual(self.total("codex", full, tail), 200)

    def test_relative_path_in_the_model_field_does_not_leave_the_record(self) -> None:
        line = claude_line()
        line["message"]["model"] = "private/customer.json"
        self.assertEqual(self.records("claude", self.write("a.jsonl", [line]), "m")[0]["model"], "unknown")

    def test_rebuilt_total_outranks_a_copy_with_no_baseline(self) -> None:
        full = self.write("full.jsonl", [META, token_count(1, last=10), token_count(2, total=100)])
        tail = self.write("tail.jsonl", [META, token_count(2, total=100)])
        self.assertEqual(self.total("codex", full, tail), 100)

    def test_line_uuid_picks_the_request_when_the_message_id_is_shared(self) -> None:
        lines = [dict(claude_line(request="r1"), uuid="u1"), dict(claude_line(request="r2"), uuid="u2"),
                 dict(claude_line(request=None, output=150), uuid="u1")]
        path = self.write("a.jsonl", lines)
        self.assertEqual(self.total("claude", path), CLAUDE_TOTAL * 2 + 100)

    def test_of_two_rebuilt_totals_the_one_with_more_history_wins(self) -> None:
        full = self.write("full.jsonl", [META, token_count(1, last=10), token_count(2, last=20),
                                         token_count(3, total=100)])
        tail = self.write("tail.jsonl", [META, token_count(2, last=20), token_count(3, total=100)])
        self.assertEqual(self.total("codex", full, tail), 100)
        self.assertEqual(self.total("codex", tail, full), 100)

    def test_ids_of_an_ambiguous_copy_still_lead_to_its_candidates(self) -> None:
        bare = claude_line(request=None, message=None)
        lines = [dict(claude_line(request="r1"), uuid="u1"), dict(claude_line(request="r2"), uuid="u2"),
                 dict(claude_line(request=None), uuid="u3"), dict(bare, uuid="u3")]
        self.assertEqual(self.total("claude", self.write("a.jsonl", lines)), 2 * CLAUDE_TOTAL)

    def test_codex_identity_is_reported_as_derived(self) -> None:
        path = self.write("a.jsonl", codex_lines())
        merged = identity.merge(self.records("codex", path, "laptop"))
        self.assertEqual(merged["coverage"]["identityBasis"], {"provider_id": 0, "fingerprint": 3, "unverifiable": 0})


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
