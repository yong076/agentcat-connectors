from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_claude_statusline_windows as window_tests
from test_agentcat import agentcat
import agentcat_local_experience as experience


class SessionProjectionTests(unittest.TestCase):
    def test_wait_continue_stop_and_expiry(self):
        events = [experience.session_observation("PermissionRequest", {}, "opaque", 100)]
        self.assertEqual(experience.session_summary(events, 101)["waiting"], 1)
        events.append(experience.session_observation("PostToolUse", {}, "opaque", 102))
        result = experience.session_summary(events, 103)
        self.assertEqual((result["waiting"], result["running"]), (0, 1))
        events.append(experience.session_observation("Stop", {}, "opaque", 104))
        self.assertEqual(experience.session_summary(events, 104)["completed"], 1)
        self.assertEqual(experience.session_summary(events, 705)["completed"], 0)

    def test_failed_tool_continuation_and_session_end_clear_waiting(self):
        for event, state in (("PostToolUseFailure", "running"), ("SessionEnd", "completed")):
            events = [experience.session_observation("PermissionRequest", {}, "opaque", 100),
                      experience.session_observation(event, {}, "opaque", 101)]
            result = experience.session_summary(events, 102)
            self.assertEqual(result["waiting"], 0)
            self.assertEqual(result[state], 1)

    def test_concurrent_sessions_are_independent_and_future_events_rejected(self):
        events = [experience.session_observation("PermissionRequest", {}, "first", 100),
                  experience.session_observation("Stop", {}, "second", 100),
                  experience.session_observation("PermissionRequest", {}, "future", 200)]
        result = experience.session_summary(events, 101)
        self.assertEqual((result["waiting"], result["completed"]), (1, 1))
        self.assertNotIn("first", json.dumps(result))

    def test_background_tool_hook_finishing_late_does_not_replace_a_newer_state(self):
        for event, state in (("Stop", "completed"), ("PermissionRequest", "waiting")):
            newer = experience.session_observation(event, {}, "opaque", 103, started_at=102.4)
            late = experience.session_observation("PostToolUse", {}, "opaque", 105, started_at=101.2)
            self.assertEqual(experience.session_summary([newer, late], 106)[state], 1, event)

    def test_tool_hook_that_started_slowly_does_not_reopen_a_finished_turn(self):
        stop = experience.session_observation("Stop", {}, "opaque", 100, started_at=100.0)
        slow = experience.session_observation("PostToolUse", {}, "opaque", 102, started_at=101.5)
        self.assertEqual(experience.session_summary([stop, slow], 103)["completed"], 1)
        prompt = experience.session_observation("UserPromptSubmit", {}, "opaque", 102, started_at=102.0)
        self.assertEqual(experience.session_summary([stop, slow, prompt], 103)["running"], 1)
        later = experience.session_observation("PostToolUse", {}, "opaque", 110, started_at=110.0)
        self.assertEqual(experience.session_summary([stop, later], 111)["running"], 1)

    def test_only_the_call_that_asked_can_clear_a_fresh_permission_wait(self):
        def tool(call, at):
            return experience.session_observation("PostToolUse", {}, "opaque", int(at), started_at=at, call=call)
        ask = experience.session_observation("PermissionRequest", {}, "opaque", 100, started_at=100.0, call="b")
        remind = experience.session_observation(
            "Notification", {"notification_type": "permission_prompt"}, "opaque", 106, started_at=106.0)
        self.assertEqual(experience.session_summary([ask, tool("a", 102.0)], 103)["waiting"], 1)
        self.assertEqual(experience.session_summary([ask, tool("b", 102.0)], 103)["running"], 1)
        self.assertEqual(experience.session_summary([ask, remind, tool("a", 107.0)], 108)["waiting"], 1)
        self.assertEqual(experience.session_summary([ask, remind, tool("b", 107.0)], 108)["running"], 1)

    def test_start_time_from_before_a_clock_step_does_not_win(self):
        stepped = experience.session_observation("PostToolUse", {}, "opaque", 100, started_at=400.0)
        stop = experience.session_observation("Stop", {}, "opaque", 101, started_at=101.0)
        self.assertEqual(experience.session_summary([stepped, stop], 102)["completed"], 1)

    def test_only_known_notification_types_change_state(self):
        self.assertIsNone(experience.session_observation("Notification", {"message": "permission needed"}, "opaque", 100))
        self.assertEqual(experience.session_observation("Notification", {"notification_type": "permission_prompt"}, "opaque", 100)["state"], "waiting")


class HookStorageTests(unittest.TestCase):
    # Reuse the sandbox lifecycle without inheriting its test methods.
    setUp = window_tests.ClaudeStatuslineWindowTests.setUp
    account = window_tests.ClaudeStatuslineWindowTests.account

    def test_hook_projection_is_collector_owned_and_snapshot_has_no_session_id(self):
        with patch.object(agentcat.time, "time", return_value=1000):
            agentcat.store_event("claude", "claude-hook", "PermissionRequest", {
                "session_id": "private-session", "prompt": "private prompt", "cwd": "/private/repo",
                "tool_input": {"query": "private customer information"},
                "tool_response": {"result": "private source code"},
                "_agentcat_session": {"session": "forged", "state": "completed", "observedAt": 1000},
            })
            result = agentcat.local_session_summary()
        self.assertEqual(result["waiting"], 1)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("forged", json.dumps(result))
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            stored = conn.execute("select payload_json from events order by id desc limit 1").fetchone()[0]
        self.assertNotIn("private", stored)
        self.assertEqual(set(json.loads(stored)), {"_agentcat_session"})

    def test_permission_and_its_tool_result_share_an_opaque_call_key(self):
        def store(event, command, at):
            with patch.object(agentcat.time, "time", return_value=at):
                agentcat.store_event("claude", "claude-hook", event, {
                    "session_id": "private-session", "tool_name": "Bash",
                    "tool_input": {"command": command}, "tool_response": "private output"}, started_at=float(at))
                return agentcat.local_session_summary()
        store("PermissionRequest", "private second", 1000)
        self.assertEqual(store("PostToolUse", "private first", 1001)["waiting"], 1)
        self.assertEqual(store("PostToolUse", "private second", 1002)["running"], 1)
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            self.assertNotIn("private", json.dumps(conn.execute("select payload_json from events").fetchall()))
