"""A forked Codex session must not book its parent's history as new usage.

Codex carries the parent's cumulative counter into a fork. The fork's rollout
therefore opens with a ``total_token_usage`` that restates everything the parent
already spent, and ``threads.tokens_used`` repeats it under the fork's row.
Shapes below are taken from the public report (agent-cat-releases#52).
"""
import datetime as dt
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from test_home_discovery import HomeDiscoveryTestCase, UUID_A, UUID_B, UUID_C, agentcat

PARENT, FORK, OTHER_FORK = UUID_A, UUID_B, UUID_C
PROJECT = "/Users/me/projects/forked"

# The first token_count of the reported fork, verbatim.
INHERITED_TOTAL = {
    "input_tokens": 386002167,
    "cached_input_tokens": 381658443,
    "cache_write_input_tokens": 0,
    "output_tokens": 318526,
    "reasoning_output_tokens": 25303,
    "total_tokens": 386320693,
}
RESTATED_LAST = {
    "input_tokens": 0,
    "cached_input_tokens": 0,
    "cache_write_input_tokens": 0,
    "output_tokens": 0,
    "reasoning_output_tokens": 0,
    "total_tokens": 31477,
}
INHERITED_TOKENS = 386320693


def _usage(input_tokens: int, cached: int, output: int) -> dict:
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": output,
        "reasoning_output_tokens": 0,
        "total_tokens": input_tokens + output,
    }


def _plus(total: dict, turn: dict) -> dict:
    return _usage(
        total["input_tokens"] + turn["input_tokens"],
        total["cached_input_tokens"] + turn["cached_input_tokens"],
        total["output_tokens"] + turn["output_tokens"],
    )


class CodexForkAccountingTests(HomeDiscoveryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.codex = agentcat.HOME / ".codex"
        self.codex.mkdir(parents=True, exist_ok=True)
        self.now = dt.datetime.now(dt.timezone.utc)
        agentcat._CODEX_SQLITE_SNAPSHOT_MEMO = None

    # -- fixtures ---------------------------------------------------------

    def _stamp(self) -> str:
        self.now += dt.timedelta(milliseconds=1)
        return self.now.isoformat()

    def _meta(self, thread_id: str, forked_from: str = "") -> dict:
        payload = {"id": thread_id, "cwd": PROJECT, "cli_version": "0.180.0"}
        if forked_from:
            payload["forked_from_id"] = forked_from
        return {"timestamp": self._stamp(), "type": "session_meta", "payload": payload}

    def _token_count(self, last, total) -> dict:
        info = {"model_context_window": 258400}
        if total is not None:
            info["total_token_usage"] = total
        if last is not None:
            info["last_token_usage"] = last
        return {"timestamp": self._stamp(), "type": "event_msg", "payload": {"type": "token_count", "info": info}}

    def _rollout(self, thread_id: str) -> Path:
        directory = self.codex / "sessions" / "2026" / "12" / "23"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"rollout-2026-12-23T13-00-00-{thread_id}.jsonl"

    def _append(self, thread_id: str, *lines: dict) -> Path:
        path = self._rollout(thread_id)
        with path.open("a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        return path

    def _fork_header(self, thread_id: str = FORK) -> list:
        # A fork writes its own session_meta, then embeds its parent's.
        return [
            self._meta(thread_id, forked_from=PARENT),
            self._meta(PARENT),
            {"timestamp": self._stamp(), "type": "turn_context", "payload": {"model": "gpt-5.4", "cwd": PROJECT}},
        ]

    def _threads(self, rows: dict) -> None:
        db_path = self.codex / "state_5.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "create table if not exists threads(id text primary key, rollout_path text, updated_at, "
                "cwd text, tokens_used integer not null default 0, model text)"
            )
            for thread_id, tokens in rows.items():
                conn.execute(
                    "insert or replace into threads values (?, ?, ?, ?, ?, ?)",
                    (thread_id, str(self._rollout(thread_id)), self._stamp(), PROJECT, tokens, "gpt-5.4"),
                )
            conn.commit()

    def _file_cursor(self, thread_id: str) -> dict:
        return agentcat.load_codex_sessions_cursor()["files"]["session:" + thread_id]

    # -- rollout accounting ----------------------------------------------

    def test_reported_fork_counts_only_its_own_turns(self) -> None:
        turn = _usage(120000, 100000, 500)
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(RESTATED_LAST, INHERITED_TOTAL),
            self._token_count(turn, _plus(INHERITED_TOTAL, turn)),
        )

        snapshot = agentcat.codex_sessions_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["all"], 120500)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 20000)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 100000)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 500)
        self.assertEqual(sum(snapshot["dailyTokens"].values()), 120500)
        self.assertEqual(sum(snapshot["hourlyTokens"].values()), 120500)
        meta = self._file_cursor(FORK)
        self.assertTrue(meta["forked"])
        self.assertEqual(meta["inheritedTokens"], INHERITED_TOKENS)
        self.assertFalse(meta["sawDivergentTotals"])

    def test_inherited_baseline_survives_an_incremental_read(self) -> None:
        self._append(FORK, *self._fork_header(), self._token_count(RESTATED_LAST, INHERITED_TOTAL))
        first = agentcat.codex_sessions_snapshot()
        self.assertEqual(first["status"], "no_token_events_yet")
        self.assertEqual(self._file_cursor(FORK)["turns"], 0)

        # Persist and drop the in-memory cursor: the daemon restarted in between.
        agentcat.save_codex_sessions_cursor(agentcat.load_codex_sessions_cursor())
        agentcat._CODEX_CURSOR_CACHE = None
        grown = _plus(INHERITED_TOTAL, _usage(600, 0, 100))
        # Restated again on resume, then a total-only record: growth is measured
        # from the inherited seed, which only the stored baseline can provide.
        self._append(FORK, self._token_count(RESTATED_LAST, INHERITED_TOTAL), self._token_count(None, grown))

        snapshot = agentcat.codex_sessions_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 700)
        self.assertEqual(self._file_cursor(FORK)["inheritedTokens"], INHERITED_TOKENS)

    def test_growth_after_a_restart_is_measured_from_the_stored_baseline(self) -> None:
        self._append(FORK, *self._fork_header(), self._token_count(RESTATED_LAST, INHERITED_TOTAL))
        agentcat.codex_sessions_snapshot()
        agentcat.save_codex_sessions_cursor(agentcat.load_codex_sessions_cursor())
        agentcat._CODEX_CURSOR_CACHE = None

        # Nothing restates the inherited total this time. Without the stored
        # baseline this total-only record would be read as inherited itself.
        self._append(FORK, self._token_count(None, _plus(INHERITED_TOTAL, _usage(600, 0, 100))))

        self.assertEqual(agentcat.codex_sessions_snapshot()["tokens"]["all"], 700)
        self.assertEqual(self._file_cursor(FORK)["inheritedTokens"], INHERITED_TOKENS)

    def test_only_a_stated_zero_marks_the_total_as_inherited(self) -> None:
        # An empty or unrecognised per-turn block states nothing: the first
        # total of an ordinary session is still its first turn.
        for thread_id, block in ((PARENT, {}), (OTHER_FORK, {"tokens": 0})):
            self._append(
                thread_id,
                self._meta(thread_id),
                self._token_count(block, _usage(1000, 0, 200)),
            )

        self.assertEqual(agentcat.codex_sessions_snapshot()["tokens"]["all"], 2400)

    def test_record_without_a_cumulative_total_leaves_the_fork_undecided(self) -> None:
        turn = _usage(2000, 0, 500)
        self._append(FORK, *self._fork_header(), self._token_count(turn, None))
        self._threads({PARENT: INHERITED_TOKENS, FORK: INHERITED_TOKENS + 2500})

        snapshot = agentcat.codex_sessions_snapshot()

        # The turn is counted from its own block; what the fork inherited is not
        # known yet, so the thread table leaves the fork's row out.
        self.assertEqual(snapshot["tokens"]["all"], 2500)
        self.assertIsNone(self._file_cursor(FORK)["inheritedTokens"])
        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], INHERITED_TOKENS)

    def test_first_total_after_a_per_turn_only_record_is_not_booked_as_usage(self) -> None:
        first, second = _usage(2000, 0, 500), _usage(300, 0, 100)
        total = _plus(_plus(INHERITED_TOTAL, first), second)
        for thread_id, record in ((FORK, self._token_count(second, total)), (OTHER_FORK, self._token_count(None, total))):
            self._append(thread_id, *self._fork_header(thread_id), self._token_count(first, None), record)

        snapshot = agentcat.codex_sessions_snapshot()

        # Per-turn counts are booked as they are; a total that arrives with none
        # cannot be split, so nothing of it is booked. Never the parent's history.
        self.assertEqual(snapshot["tokens"]["all"], (2500 + 400) + 2500)
        self.assertEqual(self._file_cursor(FORK)["inheritedTokens"], INHERITED_TOKENS + 2500)
        self.assertEqual(self._file_cursor(OTHER_FORK)["inheritedTokens"], INHERITED_TOKENS + 2900)

    def test_fork_with_a_zero_counter_counts_its_first_total_only_turn(self) -> None:
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(None, _usage(0, 0, 0)),
            self._token_count(None, _usage(1000, 0, 200)),
        )
        self._threads({PARENT: INHERITED_TOKENS, FORK: 1200})

        self.assertEqual(agentcat.codex_sessions_snapshot()["tokens"]["all"], 1200)
        self.assertEqual(self._file_cursor(FORK)["inheritedTokens"], 0)
        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], INHERITED_TOKENS + 1200)

    def test_fork_whose_first_record_is_a_real_turn_stays_deduplicated(self) -> None:
        turn = _usage(50000, 40000, 300)
        total = _plus(INHERITED_TOTAL, turn)
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(turn, total),
            # Codex repeats a token_count when only the rate limits changed.
            self._token_count(turn, total),
        )

        snapshot = agentcat.codex_sessions_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 50300)
        meta = self._file_cursor(FORK)
        self.assertEqual(meta["inheritedTokens"], INHERITED_TOKENS)
        self.assertFalse(meta["sawDivergentTotals"])

    def test_subagent_fork_with_a_fresh_counter_counts_from_its_first_turn(self) -> None:
        first = _usage(166063, 150000, 237)
        second = _usage(168264, 160000, 101)
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(first, first),
            self._token_count(second, _plus(first, second)),
        )

        snapshot = agentcat.codex_sessions_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 166300 + 168365)
        self.assertEqual(self._file_cursor(FORK)["inheritedTokens"], 0)

    def test_fork_without_a_per_turn_block_treats_its_first_total_as_inherited(self) -> None:
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(None, INHERITED_TOTAL),
            self._token_count(None, _plus(INHERITED_TOTAL, _usage(900, 0, 100))),
        )

        self.assertEqual(agentcat.codex_sessions_snapshot()["tokens"]["all"], 1000)

    def test_restated_total_at_the_start_of_any_rollout_is_not_usage(self) -> None:
        turn = _usage(4000, 1000, 200)
        self._append(
            PARENT,
            self._meta(PARENT),
            self._token_count(RESTATED_LAST, INHERITED_TOTAL),
            self._token_count(turn, _plus(INHERITED_TOTAL, turn)),
        )

        snapshot = agentcat.codex_sessions_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 4200)
        self.assertNotIn("forked", self._file_cursor(PARENT))

    def test_legacy_total_only_rollout_still_counts_from_zero(self) -> None:
        self._append(
            PARENT,
            self._meta(PARENT),
            self._token_count(None, _usage(100, 20, 5)),
            self._token_count(None, _usage(250, 50, 15)),
        )

        self.assertEqual(agentcat.codex_sessions_snapshot()["tokens"]["all"], 265)

    def _stored_cursor_with_doubled_day(self, version: int) -> str:
        """A cursor a scan really wrote (files at EOF, rebuild clock, home
        configuration), then changed only in its version and its day total."""
        turn = _usage(120000, 100000, 500)
        self._append(
            FORK,
            *self._fork_header(),
            self._token_count(RESTATED_LAST, INHERITED_TOTAL),
            self._token_count(turn, _plus(INHERITED_TOTAL, turn)),
        )
        day = agentcat.day_key_for_timestamp(self.now)
        self.assertEqual(agentcat.codex_sessions_snapshot()["dailyTokens"], {day: 120500})
        agentcat.save_codex_sessions_cursor(agentcat.load_codex_sessions_cursor())
        stored = json.loads(agentcat.CODEX_SESSIONS_CURSOR_FILE.read_text())
        stored["version"] = version
        stored["daily"] = {day: INHERITED_TOKENS + 120500}
        agentcat.CODEX_SESSIONS_CURSOR_FILE.write_text(json.dumps(stored))
        agentcat._CODEX_CURSOR_CACHE = None
        return day

    def test_cursor_from_the_previous_version_is_rebuilt(self) -> None:
        day = self._stored_cursor_with_doubled_day(agentcat.CODEX_SESSIONS_CURSOR_VERSION - 1)

        self.assertEqual(agentcat.CODEX_SESSIONS_CURSOR_VERSION, 5)
        self.assertEqual(agentcat.codex_sessions_snapshot()["dailyTokens"], {day: 120500})

    def test_same_version_cursor_is_not_rebuilt(self) -> None:
        # Control for the test above: nothing but the version triggers the rebuild.
        day = self._stored_cursor_with_doubled_day(agentcat.CODEX_SESSIONS_CURSOR_VERSION)

        self.assertEqual(agentcat.codex_sessions_snapshot()["dailyTokens"], {day: INHERITED_TOKENS + 120500})

    # -- state.sqlite thread totals --------------------------------------

    def _reported_day(self) -> None:
        """Parent thread plus the two forks of the report, each carrying its total."""
        own = _usage(14000000, 13000000, 579307)          # 14,579,307 spent in the fork
        other_first = _usage(900000, 800000, 79307)       # 979,307 spent in the other fork
        self._append(
            FORK,
            *self._fork_header(FORK),
            self._token_count(RESTATED_LAST, INHERITED_TOTAL),
            self._token_count(own, _plus(INHERITED_TOTAL, own)),
        )
        self._append(
            OTHER_FORK,
            *self._fork_header(OTHER_FORK),
            self._token_count(other_first, _plus(INHERITED_TOTAL, other_first)),
        )
        self._threads({PARENT: INHERITED_TOKENS, FORK: 400900000, OTHER_FORK: 387300000})

    def test_thread_totals_drop_what_each_fork_inherited(self) -> None:
        self._reported_day()
        agentcat.codex_sessions_snapshot()

        sqlite = agentcat.codex_sqlite_snapshot()

        expected = INHERITED_TOKENS + 14579307 + 979307
        self.assertEqual(sqlite["tokens"]["all"], expected)
        self.assertEqual([item["tokens"] for item in sqlite["projects"]["items"]], [expected])
        self.assertEqual(sqlite["threads"], 3)

    def test_snapshot_reports_the_forks_spend_not_the_parents_history(self) -> None:
        self._reported_day()

        snapshot = agentcat.codex_snapshot()

        spent_today = 14579307 + 979307
        self.assertEqual(sum(snapshot["dailyTokens"].values()), spent_today)
        self.assertEqual(snapshot["tokens"]["today"], spent_today)
        self.assertEqual(snapshot["tokens"]["all"], INHERITED_TOKENS + spent_today)

    def test_fork_is_left_out_until_its_first_total_is_read(self) -> None:
        self._append(FORK, *self._fork_header())
        self._threads({PARENT: INHERITED_TOKENS, FORK: INHERITED_TOKENS})
        agentcat.codex_sessions_snapshot()
        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], INHERITED_TOKENS)

        turn = _usage(2000, 0, 500)
        self._append(
            FORK,
            self._token_count(RESTATED_LAST, INHERITED_TOTAL),
            self._token_count(turn, _plus(INHERITED_TOTAL, turn)),
        )
        self._threads({FORK: INHERITED_TOKENS + 2500})
        agentcat.codex_sessions_snapshot()

        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], INHERITED_TOKENS + 2500)

    def test_rebuild_keeps_the_inherited_total_of_a_fork_no_longer_scanned(self) -> None:
        self._reported_day()
        agentcat.codex_sessions_snapshot()
        expected = INHERITED_TOKENS + 14579307 + 979307
        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], expected)

        # The fork's rollout is gone; its row in the thread table is not.
        self._rollout(FORK).unlink()
        agentcat.codex_sessions_snapshot(force_rebuild=True)

        self.assertEqual(agentcat.load_codex_sessions_cursor()["forkBaselines"][FORK], INHERITED_TOKENS)
        self.assertEqual(agentcat.codex_sqlite_snapshot()["tokens"]["all"], expected)

    def test_project_daily_books_only_what_the_forks_spent(self) -> None:
        self._threads({PARENT: INHERITED_TOKENS})
        agentcat.update_project_daily({"codex": agentcat.codex_snapshot()}, now=self.now)
        self.assertEqual(agentcat.load_project_daily(), {})

        self._reported_day()
        agentcat.update_project_daily({"codex": agentcat.codex_snapshot()}, now=self.now)

        booked = [
            entry["providers"]["codex"]["tokens"]
            for labels in agentcat.load_project_daily().values()
            for entry in labels.values()
        ]
        self.assertEqual(booked, [14579307 + 979307])
