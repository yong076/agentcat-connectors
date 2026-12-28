import datetime as dt
import json
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "lib"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
import agentcat_cli_probe as cli_probe  # noqa: E402
from sandbox import redirect_module_paths, restore_module_paths  # noqa: E402

agentcat = SourceFileLoader("cli_probe_agentcat_module", str(REPO_ROOT / "bin" / "agentcat")).load_module()

USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 8% used · resets Sep 24 at 11:10pm (Asia/Seoul)
Current week (all models): 27% used · resets Sep 29 at 8pm (Asia/Seoul)
Current week (Fable): 13% used · resets Sep 29 at 8pm (Asia/Seoul)

What's contributing to your limits usage?
Last 24h · 2115 requests · 8 sessions
  97% of your usage came from subagent-heavy sessions
"""

SEOUL_NOON = dt.datetime(2026, 9, 24, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))

# Claude Code 2.1.358, 2026-12-28.
USAGE_TEXT_WITH_PROGRESS = """You are currently using your subscription to power your Claude Code usage

Current session: 5% used · 1h 46m of 5h · resets Dec 28 at 5:10pm (Asia/Seoul)
Current week (all models): 65% used · day 7 of 7 · resets Dec 29 at 3am (Asia/Seoul)
Current week (Fable): 74% used · resets Dec 29 at 3am (Asia/Seoul)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap
"""
SIGNED_OUT_TEXT = """Estimated cost:        $0.0000
Total duration (API):  0s
Total duration (wall): 0s
Total code changes:    0 lines added, 0 lines removed
Usage:                 0 input, 0 output, 0 cache read, 0 cache write
"""


class ClaudeUsageParsingTests(unittest.TestCase):
    def test_parses_session_week_and_model_windows(self):
        windows = cli_probe.parse_claude_usage(USAGE_TEXT, SEOUL_NOON)
        self.assertEqual([w["id"] for w in windows], ["claude:5h", "claude:7d", "claude:7d:fable"])
        self.assertEqual([w["usedPercent"] for w in windows], [8.0, 27.0, 13.0])
        self.assertEqual(windows[0]["windowDurationMins"], 300)
        self.assertTrue(windows[1]["primary"])
        self.assertEqual(windows[2]["model"], "Fable")
        # "97% of your usage came from ..." is commentary, not a window.
        self.assertEqual(len(windows), 3)

    def test_reset_times_resolve_in_the_stated_zone(self):
        reset = cli_probe.parse_claude_reset("Sep 24 at 11:10pm (Asia/Seoul)", SEOUL_NOON)
        expected = dt.datetime(2026, 9, 24, 23, 10, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        self.assertEqual(reset, int(expected.timestamp()))
        eight = cli_probe.parse_claude_reset("Sep 29 at 8pm (Asia/Seoul)", SEOUL_NOON)
        self.assertEqual(eight, int(dt.datetime(2026, 9, 29, 20, 0, tzinfo=dt.timezone(dt.timedelta(hours=9))).timestamp()))

    def test_current_cli_comma_reset_format_parses(self):
        # Claude Code 2026-09 prints `resets Sep 26, 4:09pm (Asia/Seoul)`.
        kst = dt.timezone(dt.timedelta(hours=9))
        reset = cli_probe.parse_claude_reset("Sep 26, 4:09pm (Asia/Seoul)", SEOUL_NOON)
        self.assertEqual(reset, int(dt.datetime(2026, 9, 26, 16, 9, tzinfo=kst).timestamp()))
        windows = cli_probe.parse_claude_usage(
            "Current session: 64% used · resets Sep 26, 4:09pm (Asia/Seoul)\n"
            "Current week (all models): 88% used · resets Sep 29, 7:59pm (Asia/Seoul)\n",
            SEOUL_NOON,
        )
        self.assertEqual([w["id"] for w in windows], ["claude:5h", "claude:7d"])
        self.assertEqual(windows[1]["resetsAt"], int(dt.datetime(2026, 9, 29, 19, 59, tzinfo=kst).timestamp()))

    def test_progress_text_between_percent_and_reset_keeps_every_window(self):
        # `day 7 of 7` hid the session and all-models lines, so the account's only
        # number was the Fable cap: 74% used while 65% of the week was.
        kst = dt.timezone(dt.timedelta(hours=9))
        now = dt.datetime(2026, 12, 28, 14, 0, tzinfo=kst)
        windows = cli_probe.parse_claude_usage(USAGE_TEXT_WITH_PROGRESS, now)
        self.assertEqual([(w["id"], w["usedPercent"]) for w in windows],
                         [("claude:5h", 5.0), ("claude:7d", 65.0), ("claude:7d:fable", 74.0)])
        week = int(dt.datetime(2026, 12, 29, 3, 0, tzinfo=kst).timestamp())
        self.assertEqual([w["resetsAt"] for w in windows],
                         [int(dt.datetime(2026, 12, 28, 17, 10, tzinfo=kst).timestamp()), week, week])

    def test_parts_the_cli_may_add_or_drop_never_hide_the_percentage(self):
        for line in ("Current week (all models): 12% used",
                     "Current week (all models): 12% used · day 2 of 7",
                     "Current week (all models): 12% used · resets Sep 29 at 8pm (Asia/Seoul) · on pace",
                     "Current week (all models): 12% used (day 2 of 7) · resets Sep 29 at 8pm (Asia/Seoul)"):
            with self.subTest(line=line):
                (window,) = cli_probe.parse_claude_usage(line, SEOUL_NOON)
                self.assertEqual((window["id"], window["usedPercent"]), ("claude:7d", 12.0))
                self.assertEqual(window["resetsAt"] is not None, "resets" in line)

    def test_reset_with_a_year_is_not_moved(self):
        kst = dt.timezone(dt.timedelta(hours=9))
        now = dt.datetime(2026, 12, 28, 14, 0, tzinfo=kst)
        expected = int(dt.datetime(2027, 1, 1, 16, 0, tzinfo=kst).timestamp())
        for text in ("Jan 1, 2027 at 4pm (Asia/Seoul)", "Jan 1 at 4pm (Asia/Seoul)", "Jan 1, 2027, 4pm (Asia/Seoul)"):
            self.assertEqual(cli_probe.parse_claude_reset(text, now), expected, text)

    def test_time_only_reset_is_the_next_occurrence(self):
        kst = dt.timezone(dt.timedelta(hours=9))
        later = cli_probe.parse_claude_reset("4pm (Asia/Seoul)", SEOUL_NOON)
        self.assertEqual(later, int(dt.datetime(2026, 9, 24, 16, 0, tzinfo=kst).timestamp()))
        earlier = cli_probe.parse_claude_reset("9am (Asia/Seoul)", SEOUL_NOON)
        self.assertEqual(earlier, int(dt.datetime(2026, 9, 25, 9, 0, tzinfo=kst).timestamp()))

    def test_reset_in_early_january_rolls_into_next_year(self):
        december = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        reset = cli_probe.parse_claude_reset("Jan 2 at 9am (Asia/Seoul)", december)
        self.assertEqual(dt.datetime.fromtimestamp(reset, dt.timezone.utc).year, 2027)

    def test_missing_tz_database_falls_back_to_the_local_offset(self):
        from unittest import mock
        with mock.patch("zoneinfo.ZoneInfo", side_effect=KeyError("Asia/Seoul")):
            reset = cli_probe.parse_claude_reset("Sep 24 at 11:10pm (Asia/Seoul)", SEOUL_NOON)
        expected = dt.datetime(2026, 9, 24, 23, 10, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        self.assertEqual(reset, int(expected.timestamp()))

    def test_unparseable_output_yields_no_windows(self):
        self.assertEqual(cli_probe.parse_claude_usage("/usage isn't available in this environment."), [])


class ClaudeProbeTests(unittest.TestCase):
    def test_non_default_home_sets_config_dir_and_disables_session_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            default, other = Path(tmp) / ".claude", Path(tmp) / ".claude2"
            other.mkdir()
            (other / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "yo@example.com", "accountUuid": "u-1"}}))
            seen = {}

            def run(args, **kwargs):
                seen["args"], seen["env"], seen["encoding"] = args, kwargs["env"], kwargs.get("encoding")
                return subprocess.CompletedProcess(args, 0, stdout=USAGE_TEXT, stderr="")

            row = cli_probe.probe_claude_home(other, default, "/bin/claude", run=run, token_reader=lambda *_: None)
        self.assertEqual(seen["args"], ["/bin/claude", "-p", "/usage", "--no-session-persistence"])
        self.assertEqual(seen["env"]["CLAUDE_CONFIG_DIR"], str(other))
        # Windows locale code pages (cp949, cp1252) would mangle the U+00B7 separator.
        self.assertEqual(seen["encoding"], "utf-8")
        self.assertEqual(row["email"], "yo@example.com")
        self.assertEqual(row["accountID"], "u-1")
        self.assertEqual(row["status"], "ok")
        self.assertNotIn(str(other), json.dumps(row))

    def test_probe_drops_inherited_session_login_pins(self):
        # A daemon launched from a Claude Code session must not make every home
        # read that session's login.
        inherited = {
            "CLAUDE_SECURESTORAGE_CONFIG_DIR": "/elsewhere/.claude2",
            "CLAUDE_CODE_OAUTH_TOKEN": "x", "CLAUDE_CODE_SESSION_ID": "s", "CLAUDECODE": "1",
            "ANTHROPIC_AUTH_TOKEN": "x", "CLAUDE_CONFIG_DIR": "/elsewhere/.claude2",
        }
        for default_home in (True, False):
            with self.subTest(default_home=default_home), tempfile.TemporaryDirectory() as tmp:
                default = Path(tmp) / ".claude"
                home = default if default_home else Path(tmp) / ".claude3"
                home.mkdir()
                seen = {}

                def run(args, **kwargs):
                    seen["env"] = kwargs["env"]
                    return subprocess.CompletedProcess(args, 0, stdout=USAGE_TEXT, stderr="")

                with patch.dict("os.environ", inherited):
                    cli_probe.probe_claude_home(home, default, "/bin/claude", run=run, token_reader=lambda *_: None)
                for key in inherited:
                    if key != "CLAUDE_CONFIG_DIR":
                        self.assertNotIn(key, seen["env"], key)
                self.assertEqual(seen["env"].get("CLAUDE_CONFIG_DIR"), None if default_home else str(home))

    def test_subscription_ignores_daemon_api_credentials(self):
        for default_home in (True, False):
            with self.subTest(default_home=default_home), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp) / ".claude"
                home.mkdir()
                default = home if default_home else Path(tmp) / "default"
                config = home.parent if default_home else home
                (config / ".claude.json").write_text(json.dumps({"oauthAccount": {
                    "emailAddress": "subscriber@example.com", "accountUuid": "fixture"}}))
                calls = []

                def run(args, **kwargs):
                    calls.append(args)
                    self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])
                    return subprocess.CompletedProcess(args, 0, stdout=USAGE_TEXT)

                with patch.dict(cli_probe.os.environ, {"ANTHROPIC_API_KEY": "fixture-key"}, clear=True):
                    row = cli_probe.probe_claude_home(home, default, "claude", run=run,
                                                     token_reader=lambda *_: None)
                self.assertEqual(len(calls), 1)
                self.assertEqual(row["status"], "ok")
                self.assertEqual(row["windows"], cli_probe.parse_claude_usage(USAGE_TEXT))

    def test_api_billing_rows_skip_cli_and_token_reads(self):
        cases = (("ANTHROPIC_API_KEY", "fixture-key", "api_key"),
                 ("ANTHROPIC_AUTH_TOKEN", "fixture-token", "api_key"),
                 ("CLAUDE_CODE_USE_BEDROCK", "1", "bedrock"),
                 ("CLAUDE_CODE_USE_VERTEX", "1", "vertex"))
        for setting, value, mode in cases:
            for source in (("settings",) if mode == "api_key" else ("environment", "settings")):
                with self.subTest(setting=setting, source=source), tempfile.TemporaryDirectory() as tmp:
                    home = Path(tmp)
                    env = {"HOME": str(home), "USERPROFILE": str(home)}
                    if source == "environment":
                        env[setting] = value
                    if source == "settings":
                        (home / "settings.json").write_text(json.dumps({"env": {setting: value}}))
                    with patch.dict(cli_probe.os.environ, env, clear=True), \
                         patch.object(cli_probe, "claude_access_token", side_effect=AssertionError("no token read")), \
                         patch.object(cli_probe, "fetch_claude_passes", side_effect=AssertionError("no network")):
                        row = cli_probe.probe_claude_home(home, home, "/bin/claude",
                            run=lambda *a, **kw: self.fail("API billing must not launch Claude"))
                    self.assertEqual((row["status"], row["reason"]), ("not_configured", "api_billing"))
                    self.assertEqual(row["billingMode"], mode)
                    self.assertEqual(row["windows"], [])
                    self.assertNotIn("fixture-key", json.dumps(row))
                    self.assertNotIn("fixture-token", json.dumps(row))

    def test_subscription_probe_does_not_borrow_default_home_billing_settings(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(cli_probe.os.environ,
                {"HOME": tmp, "USERPROFILE": tmp}, clear=True):
            default, other = Path(tmp) / "default", Path(tmp) / "other"
            default.mkdir()
            other.mkdir()
            (default / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "fixture-key"}}))
            (other / "settings.json").write_text(json.dumps({"env": {
                "CLAUDE_CODE_USE_BEDROCK": "0", "CLAUDE_CODE_USE_VERTEX": "false"}}))
            row = cli_probe.probe_claude_home(other, default, "/bin/claude",
                run=lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=USAGE_TEXT),
                token_reader=lambda *_: None)
        self.assertEqual(row["status"], "ok")
        self.assertIsNone(row["reason"])
        self.assertTrue(row["windows"])

    def test_selected_home_supplies_identity_and_details_without_global_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            default = Path(tmp) / "selected-user" / ".claude"
            other = Path(tmp) / "alternate-config"
            for home, config in ((default, default.parent / ".claude.json"),
                                 (other, other / ".claude.json")):
                with self.subTest(default_home=home == default):
                    home.mkdir(parents=True)
                    config.write_text(json.dumps({"oauthAccount": {
                        "emailAddress": "selected@example.com", "accountUuid": "selected-account",
                        "organizationRateLimitTier": "max_5x", "hasExtraUsageEnabled": False,
                    }}))
                    with patch.dict(cli_probe.os.environ,
                            {"HOME": tmp, "USERPROFILE": tmp}, clear=True), \
                         patch.object(Path, "home", side_effect=RuntimeError("Could not determine home directory")):
                        row = cli_probe.probe_claude_home(home, default, "/bin/claude",
                            run=lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=USAGE_TEXT),
                            token_reader=lambda *_: None)
                    self.assertEqual(row["status"], "ok")
                    self.assertEqual(row["email"], "selected@example.com")
                    self.assertEqual(row["accountID"], "selected-account")
                    self.assertEqual(row["plan"], "Max")
                    self.assertFalse(row["extraUsageEnabled"])

    def test_timeout_is_an_error_row_not_an_exception(self):
        def run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, 60)

        with tempfile.TemporaryDirectory() as tmp:
            row = cli_probe.probe_claude_home(Path(tmp), Path(tmp) / "x", "/bin/claude", run=run, token_reader=lambda *_: None)
        self.assertEqual((row["status"], row["reason"]), ("error", "cli_timeout"))

    def _probe_without_limits(self, usage, status):
        calls = []

        def run(args, **kwargs):
            calls.append((args[1:], kwargs["env"].get("CLAUDE_CONFIG_DIR")))
            if args[1:] == ["auth", "status"]:
                if isinstance(status, Exception):
                    raise status
                return subprocess.CompletedProcess(args, 1, stdout=status, stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=usage, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".claude4"
            home.mkdir()
            row = cli_probe.probe_claude_home(home, Path(tmp) / ".claude", "/bin/claude", run=run, token_reader=lambda *_: None)
        self.assertTrue(all(config == str(home) for _, config in calls))
        return row["reason"], [args for args, _ in calls]

    def test_ended_login_is_named_by_the_clis_own_status(self):
        usage, status = ["-p", "/usage", "--no-session-persistence"], ["auth", "status"]
        self.assertEqual(self._probe_without_limits(SIGNED_OUT_TEXT, '{"loggedIn": false, "authMethod": "none"}'),
                         ("cli_login_expired", [usage, status]))
        # An API-key home prints the same cost summary; it must not be told to sign in.
        for answer in ('{"loggedIn": true, "authMethod": "api_key"}', "not json", "[]",
                       subprocess.TimeoutExpired("claude", 20), OSError("gone")):
            with self.subTest(answer=answer):
                self.assertEqual(self._probe_without_limits(SIGNED_OUT_TEXT, answer), ("usage_unparsed", [usage, status]))
        # Older CLIs have no `auth status`; only the cost summary leads to that call.
        self.assertEqual(self._probe_without_limits("/usage isn't available in this environment.", "{}"),
                         ("usage_unparsed", [usage]))


class LastGoodTests(unittest.TestCase):
    NOW = 1_798_430_000

    def _good(self, **fields):
        row = {"provider": "claude", "homeKey": "a" * 16, "email": "yo@example.com", "accountID": "u-1", "status": "ok",
               "reason": None, "fetchedAt": self.NOW - 3600, "rateLimitReached": True, "windows": [
                   {"id": "claude:5h", "usedPercent": 100.0, "resetsAt": self.NOW - 60},
                   {"id": "claude:7d", "usedPercent": 40.0, "resetsAt": self.NOW + 86400}]}
        return {**row, **fields}

    def _failed(self, **fields):
        return {"provider": "claude", "homeKey": "a" * 16, "email": "yo@example.com", "accountID": "u-1", "status": "error",
                "reason": "cli_timeout", "windows": [], "fetchedAt": self.NOW, **fields}

    def test_failed_check_keeps_the_numbers_with_their_own_time(self):
        kept = cli_probe.keep_last_good(self._failed(), self._good(), self.NOW)
        self.assertEqual((kept["status"], kept["fetchedAt"]), ("ok", self.NOW - 3600))
        # A window that reset since then is unknown now, and so is "limit reached".
        self.assertEqual([w["id"] for w in kept["windows"]], ["claude:7d"])
        self.assertNotIn("rateLimitReached", kept)
        self.assertEqual(kept["lastFailure"], {"reason": "cli_timeout", "at": self.NOW})
        # Failing again does not make the numbers younger.
        again = cli_probe.keep_last_good(self._failed(), kept, self.NOW + 300)
        self.assertEqual(again["fetchedAt"], self.NOW - 3600)

    def test_a_half_written_login_file_is_not_a_sign_out(self):
        def fail(*_args, **_kwargs):
            raise subprocess.TimeoutExpired("cli", 1)
        with tempfile.TemporaryDirectory() as tmp:
            codex, claude = Path(tmp) / ".codex-2", Path(tmp) / ".claude-2"
            codex.mkdir(), claude.mkdir()
            checks = (
                (codex / "auth.json", "codex", lambda: cli_probe.probe_codex_home(codex, lambda _home: Mock(start=fail))),
                (claude / ".claude.json", "claude", lambda: cli_probe.probe_claude_home(
                    claude, Path(tmp) / ".claude", "claude", run=fail)),
            )
            for path, provider, probe in checks:
                for text, kept in (('{"tokens": {"acc', True), ("{}", False), (None, False)):
                    with self.subTest(provider=provider, text=text):
                        path.write_text(text) if text is not None else path.unlink()
                        row = probe()
                        good = self._good(provider=provider, homeKey=row["homeKey"])
                        result = cli_probe.keep_last_good(row, good, self.NOW)
                        self.assertEqual(result["status"], "ok" if kept else "error")

    def test_nothing_is_kept_when_the_answer_is_known_or_too_old(self):
        for name, failed, previous in (
            ("login ended", self._failed(reason="cli_login_expired"), self._good()),
            ("another account", self._failed(accountID="u-2"), self._good()),
            ("another home", self._failed(homeKey="b" * 16), self._good()),
            ("signed out", self._failed(reason="usage_unparsed", email=None, accountID=None, signedOut=True), self._good()),
            ("a day old", self._failed(), self._good(fetchedAt=self.NOW - 86401)),
            ("from the future", self._failed(), self._good(fetchedAt=self.NOW + 60)),
            ("all windows reset", self._failed(), self._good(windows=[{"id": "claude:5h", "resetsAt": self.NOW - 1}])),
            ("failed before too", self._failed(), self._failed()),
            ("no history", self._failed(), None),
        ):
            with self.subTest(name):
                self.assertIs(cli_probe.keep_last_good(failed, previous, self.NOW), failed)
        fresh = self._good(fetchedAt=self.NOW)
        self.assertIs(cli_probe.keep_last_good(fresh, self._good(), self.NOW), fresh)


class OrcaSignInTests(unittest.TestCase):
    NOW = 1_798_433_100

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.default = Path(self._tmp.name) / ".claude"
        self.home = Path(self._tmp.name) / "orca/claude-profiles/p-1/home"
        self.home.mkdir(parents=True)
        self._sign_in("yo@example.com")

    def _sign_in(self, email):
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": email, "accountUuid": "u-1", "organizationRateLimitTier": "default_claude_max_20x"}}))

    def _payload(self, provenance="profile:p-1", **quota):
        # Shape of `orca account list --json`, Orca on macOS, 2026-12-28.
        return {"ok": True, "result": {
            "claude": {"accounts": [{"id": "p-1", "email": "Yo@example.com", "managedAuthRuntime": "host", "home": str(self.home)}]},
            "rateLimits": {"claude": {
                "provider": "claude", "session": None,
                "weekly": {"usedPercent": 57, "windowMinutes": 10080, "resetsAt": (self.NOW + 86400) * 1000},
                "fableWeekly": {"usedPercent": 26, "windowMinutes": 10080, "resetsAt": (self.NOW + 86400) * 1000},
                "updatedAt": (self.NOW - 20) * 1000, "status": "ok",
                "status": "ok", "usageMetadata": {"authProvenance": provenance}, **quota}, "inactiveClaudeAccounts": []}}}

    def test_sign_in_that_lives_only_in_orca_becomes_an_account_row(self):
        (row,) = cli_probe.orca_claude_rows(self._payload(), self.default, self.NOW)
        self.assertEqual((row["provider"], row["status"], row["email"], row["accountID"]), ("claude", "ok", "yo@example.com", "u-1"))
        self.assertEqual([(w["id"], w["usedPercent"], w["model"], w["primary"]) for w in row["windows"]],
                         [("claude:7d", 57.0, None, True), ("claude:7d:fable", 26.0, "Fable", False)])
        self.assertEqual(row["windows"][0]["resetsAt"], self.NOW + 86400)
        self.assertEqual(row["fetchedAt"], self.NOW - 20)  # Orca's own check time.
        self.assertNotIn(str(self.home), json.dumps(row))

    def test_numbers_are_used_only_for_the_profile_they_name(self):
        for quota in ({"provenance": "profile:p-2"}, {"provenance": "system"}, {"provenance": None},
                      {"weekly": {"usedPercent": 57, "windowMinutes": 1440}, "fableWeekly": None},
                      {"weekly": {"usedPercent": 157, "windowMinutes": 10080}, "fableWeekly": None},
                      {"updatedAt": None}, {"updatedAt": (self.NOW + 3600) * 1000}):
            with self.subTest(quota=quota):
                (row,) = cli_probe.orca_claude_rows(self._payload(**quota), self.default, self.NOW)
                self.assertEqual((row["status"], row["reason"], row["windows"]), ("error", "usage_unavailable", []))

    def test_home_of_another_account_or_a_broken_list_gives_no_row(self):
        self._sign_in("other@example.com")
        self.assertEqual(cli_probe.orca_claude_rows(self._payload(), self.default, self.NOW), [])
        for payload in (None, [], {"ok": False}, {"ok": True, "result": {}}, {"ok": True, "result": {"claude": {"accounts": None}}}):
            with self.assertRaises(ValueError):
                cli_probe.orca_claude_rows(payload, self.default, self.NOW)


class GitHubAccountTests(unittest.TestCase):
    def test_a_gh_that_did_not_answer_is_not_a_signed_out_gh(self):
        def run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, 10)

        with self.assertRaises(subprocess.TimeoutExpired):
            cli_probe.gh_accounts(run)


class _FakeTokenModule:
    def __init__(self, candidates, usage=None):
        self.candidates, self.usage, self.calls = candidates, usage, 0

    def _credential_candidates(self, _home):
        return self.candidates

    def _live_usage(self, _token):
        self.calls += 1
        return self.usage


class TokenProbeTests(unittest.TestCase):
    def test_expired_token_is_reported_and_never_used(self):
        module = _FakeTokenModule([{"access": "t", "expires": int(time.time()) - 10, "raw": {}}])
        row = cli_probe.probe_token_home("kimi", Path("/nonexistent"), module, "access")
        self.assertEqual(row["reason"], "cli_login_expired")
        self.assertEqual(module.calls, 0)

    def test_grok_billing_maps_weekly_window_reset_and_balances(self):
        payload = {"config": {"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": "2026-09-29T06:32:59+00:00"},
                              "creditUsagePercent": 35.0, "prepaidBalance": {"val": 0}, "onDemandCap": {"val": 0}}}
        parsed = cli_probe.parse_grok_billing(payload)
        self.assertEqual(parsed["windows"][0]["usedPercent"], 35.0)
        self.assertEqual(parsed["windows"][0]["windowDurationMins"], 10080)
        self.assertIsNotNone(parsed["windows"][0]["resetsAt"])
        self.assertEqual(parsed["balances"], {"prepaid": 0.0, "onDemandCap": 0.0})
        self.assertEqual(cli_probe.parse_grok_billing({}), {"windows": []})


class AntigravityParsingTests(unittest.TestCase):
    def test_quota_summary_groups_become_windows(self):
        payload = {"groups": [
            {"displayName": "Gemini Models", "buckets": [
                {"bucketId": "gemini-weekly", "window": "weekly", "resetTime": "2026-09-30T02:27:43Z", "remainingFraction": 0.9},
                {"bucketId": "gemini-5h", "window": "5h", "resetTime": "2026-09-24T15:27:43Z", "remainingFraction": 1},
            ]},
            {"displayName": "Claude and GPT models", "buckets": [
                {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.25},
            ]},
        ]}
        windows = cli_probe.parse_antigravity_quota_summary(payload)
        self.assertEqual([w["label"] for w in windows], ["Gemini 7d", "Gemini 5h", "Claude+GPT 7d"])
        self.assertAlmostEqual(windows[0]["usedPercent"], 10.0, places=3)
        self.assertEqual(windows[1]["windowDurationMins"], 300)
        self.assertIsNone(windows[2]["resetsAt"])
        self.assertEqual(cli_probe.parse_antigravity_quota_summary({"groups": "nope"}), [])


class KimiParsingTests(unittest.TestCase):
    def test_explicit_weekly_usage_and_limits_are_rate_windows(self):
        payload = {
            "usage": {"window": {"duration": 7, "timeUnit": "TIME_UNIT_DAY"}, "limit": "100", "used": "21", "remaining": "79", "resetTime": "2026-09-28T07:40:39.489321Z"},
            "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "100", "remaining": "100", "resetTime": "2026-09-24T15:40:39Z"}}],
        }
        windows = cli_probe.parse_kimi_usage(payload)
        self.assertEqual([(w["label"], w["windowDurationMins"], w["usedPercent"]) for w in windows],
                         [("7d", 10080, 21.0), ("5h", 300, 0.0)])
        self.assertIsNotNone(windows[0]["resetsAt"])
        self.assertEqual(cli_probe.parse_kimi_usage({"usage": {"limit": "0"}}), [])


class BillingAndPassesTests(unittest.TestCase):
    NOW = dt.datetime(2026, 9, 24, 12, 0, tzinfo=dt.timezone.utc)

    def test_future_renewal_is_exact(self):
        self.assertEqual(cli_probe.next_monthly_renewal("2026-10-13T15:20:39+00:00", self.NOW),
                         {"renewsAt": "2026-10-13T15:20:39Z", "estimated": False})

    def test_past_anchor_rolls_monthly_and_is_estimated(self):
        self.assertEqual(cli_probe.next_monthly_renewal("2024-08-01T13:25:33Z", self.NOW),
                         {"renewsAt": "2026-10-01T13:25:33Z", "estimated": True})
        # 31st clamps to the short month instead of skipping it.
        jan31 = dt.datetime(2026, 2, 10, tzinfo=dt.timezone.utc)
        self.assertEqual(cli_probe.next_monthly_renewal("2026-01-31T00:00:00Z", jan31)["renewsAt"], "2026-02-28T00:00:00Z")
        self.assertIsNone(cli_probe.next_monthly_renewal("nope", self.NOW))

    def test_codex_billing_reads_only_subscription_dates_from_id_token(self):
        import base64
        claims = {"https://api.openai.com/auth": {"chatgpt_subscription_active_until": "2026-10-13T15:20:39+00:00"}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "auth.json").write_text(json.dumps({"tokens": {"id_token": "h." + payload + ".s"}}))
            billing = cli_probe.codex_billing(Path(tmp), self.NOW)
        self.assertEqual(billing, {"renewsAt": "2026-10-13T15:20:39Z", "estimated": False})

    def test_codex_account_id_reads_auth_json_only(self):
        import base64
        claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "acct-claim"}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(cli_probe.codex_account_id(home))
            (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": "h." + payload + ".s"}}))
            self.assertEqual(cli_probe.codex_account_id(home), "acct-claim")
            (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": "acct-token", "id_token": "h." + payload + ".s"}}))
            self.assertEqual(cli_probe.codex_account_id(home), "acct-token")

    def test_claude_details_map_tier_billing_and_extra_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".claude2"
            home.mkdir()
            (home / ".claude.json").write_text(json.dumps({"oauthAccount": {
                "organizationRateLimitTier": "default_claude_max_5x",
                "subscriptionCreatedAt": "2026-09-05T04:42:31Z", "hasExtraUsageEnabled": True}}))
            details = cli_probe.claude_account_details(home, Path(tmp) / ".claude", self.NOW)
        self.assertEqual(details["plan"], "Max")
        self.assertEqual(details["billing"], {"renewsAt": "2026-10-05T04:42:31Z", "estimated": True})
        self.assertTrue(details["extraUsageEnabled"])


class ClaudePassesTests(unittest.TestCase):
    def test_grants_expand_to_one_entry_per_reset_left(self):
        payload = {"cedar_ember": {"eligible": True, "at_limit": True, "grants": [
            {"id": "g", "label": "launch reset", "resets_left": 1, "usable_now": True, "ends_at": "2026-10-22T16:00:00+00:00"}]}}
        passes = cli_probe.parse_claude_passes(payload)
        self.assertEqual(passes["available"], 1)
        self.assertTrue(passes["atLimit"])
        self.assertEqual(passes["credits"][0]["status"], "available")
        self.assertEqual(passes["credits"][0]["expiresAt"], "2026-10-22T16:00:00+00:00")
        self.assertIsNone(cli_probe.parse_claude_passes({"cedar_ember": None}))

    def test_keychain_item_is_scoped_per_config_dir(self):
        default = Path("/h/.claude")
        self.assertEqual(cli_probe.claude_keychain_service(default, default), "Claude Code-credentials")
        self.assertTrue(cli_probe.claude_keychain_service(Path("/h/.claude2"), default).startswith("Claude Code-credentials-"))

    def test_expired_token_is_skipped_not_refreshed(self):
        expired = json.dumps({"claudeAiOauth": {"accessToken": "t", "expiresAt": (time.time() - 10) * 1000}})
        run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=expired, stderr="")
        self.assertIsNone(cli_probe.claude_access_token(Path("/h/.claude"), Path("/h/.claude"), run=run))


class CopilotTests(unittest.TestCase):
    def test_premium_requests_become_a_window(self):
        payload = {"access_type_sku": "copilot_pro", "copilot_plan": "individual", "login": "octo",
                   "quota_reset_date": "2026-10-01", "quota_snapshots": {
                       "premium_interactions": {"entitlement": 300, "remaining": 120, "percent_remaining": 40.0, "unlimited": False},
                       "chat": {"entitlement": 0, "remaining": 0, "unlimited": True}}}
        parsed = cli_probe.parse_copilot_user(payload)
        self.assertTrue(parsed["subscribed"])
        self.assertEqual([(w["label"], w["usedPercent"], w["remainingCount"]) for w in parsed["windows"]], [("Premium", 60.0, 120.0)])

    def test_seat_without_premium_requests_still_has_one_headline_window(self):
        # Shape seen on a seat that reports only chat and completions: neither
        # was marked primary, so the account showed no quota at all.
        parsed = cli_probe.parse_copilot_user({"access_type_sku": "free_limited_copilot", "quota_snapshots": {
            "chat": {"entitlement": 50, "remaining": 0},
            "completions": {"entitlement": 2000, "remaining": 2000}}})
        self.assertEqual([(w["id"], w["primary"]) for w in parsed["windows"]],
                         [("copilot:chat", True), ("copilot:completions", False)])

    def test_premium_requests_lead_when_the_credit_counter_is_a_placeholder(self):
        parsed = cli_probe.parse_copilot_user({"access_type_sku": "copilot_pro", "quota_snapshots": {
            "ai_credits": {"entitlement": 0, "remaining": 0},
            "premium_interactions": {"entitlement": 300, "remaining": 120},
            "chat": {"entitlement": 50, "remaining": 0}}})
        self.assertEqual([w["id"] for w in parsed["windows"] if w["primary"]], ["copilot:premium_interactions"])

    def test_credit_counter_leads_when_it_reports_a_balance(self):
        parsed = cli_probe.parse_copilot_user({"access_type_sku": "copilot_pro", "quota_snapshots": {
            "ai_credits": {"entitlement": 1500, "remaining": 1200},
            "premium_interactions": {"entitlement": 300, "remaining": 0}}})
        self.assertEqual([w["id"] for w in parsed["windows"] if w["primary"]], ["copilot:ai_credits"])

    def test_no_access_is_not_subscribed(self):
        parsed = cli_probe.parse_copilot_user({"access_type_sku": "no_access", "can_signup_for_limited": True})
        self.assertFalse(parsed["subscribed"])
        self.assertTrue(parsed["canSignupFree"])


class IdentityHintTests(unittest.TestCase):
    def test_org_domain_beats_local_part_for_work_accounts(self):
        self.assertEqual(agentcat.cli_probe_identity_hint("hello@trappist.app"), "tr**")
        self.assertEqual(agentcat.cli_probe_identity_hint("yong@gmail.com"), "yo**")


class SnapshotReplacementTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.agentcat_home = home / ".agentcat"
        self.agentcat_home.mkdir()
        self._saved = redirect_module_paths(agentcat, home, self.agentcat_home)

    def tearDown(self):
        restore_module_paths(agentcat, self._saved)
        self._tmp.cleanup()

    def _write(self, results, generated=None):
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"generatedAt": generated or int(time.time()), "results": results})

    def test_probed_provider_replaces_borrowed_rows(self):
        now = int(time.time())
        self._write([
            {"provider": "codex", "homeKey": "a" * 16, "email": "yo@gmail.com", "plan": "pro", "status": "ok",
             "windows": [{"id": "codex:p", "label": "7d", "windowDurationMins": 10080, "usedPercent": 100.0, "remainingPercent": 0.0, "primary": True}],
             "fetchedAt": now, "rateLimitReached": True, "resetCreditsAvailable": 1,
             "resetCredits": [{"status": "available", "resetType": "codexRateLimits"}],
             "billing": {"renewsAt": "2026-10-13T15:20:39Z", "estimated": False}},
            {"provider": "codex", "homeKey": "b" * 16, "email": "hello@trappist.app", "plan": "pro", "status": "ok",
             "windows": [{"id": "codex:p", "label": "7d", "windowDurationMins": 10080, "usedPercent": 0.0, "remainingPercent": 100.0, "primary": True}],
             "fetchedAt": now},
        ])
        borrowed = [{"id": "codex:old", "providerID": "codex", "limits": {"quotas": [{"usedPercent": 100}]}}]
        with patch.object(agentcat, "codex_provider_instances_with_completeness", return_value=(borrowed, True)), \
             patch.object(agentcat, "orca_claude_provider_instances", return_value=[{"id": "claude:orca", "providerID": "claude"}]):
            rows, complete = agentcat.provider_instances_snapshot_with_completeness({})
        codex = [r for r in rows if r["providerID"] == "codex"]
        self.assertEqual({r["label"] for r in codex}, {"Codex · yo**", "Codex · tr**"})
        self.assertNotIn("codex:old", {r["id"] for r in rows})
        self.assertIn("claude:orca", {r["id"] for r in rows})
        self.assertNotIn("codex", complete)
        trappist = next(r for r in codex if r["label"].endswith("tr**"))
        self.assertEqual(trappist["limits"]["quotas"][0]["remainingPercent"], 100.0)
        self.assertFalse(trappist["limits"]["stale"])
        self.assertEqual(trappist["account"]["email"], "hello@trappist.app")
        yo = next(r for r in codex if r["label"].endswith("yo**"))
        self.assertEqual(yo["limits"]["resetCreditsAvailable"], 1)
        self.assertEqual(yo["billing"], {"renewsAt": "2026-10-13T15:20:39Z", "estimated": False})
        # The app draws a live meter only when the summary fields are present.
        self.assertEqual(trappist["limits"]["weeklyUsedPercent"], 0.0)
        self.assertIsNone(trappist["limits"]["shortUsedPercent"])

    def test_probed_codex_keeps_the_verified_identity_it_replaces(self):
        now = int(time.time())
        window = [{"id": "codex:p", "label": "7d", "windowDurationMins": 10080, "usedPercent": 10.0, "remainingPercent": 90.0, "primary": True}]
        self._write([
            {"provider": "codex", "homeKey": "a" * 16, "email": "yo@gmail.com", "accountID": "acct-yo", "status": "ok", "windows": window, "fetchedAt": now},
            {"provider": "codex", "homeKey": "b" * 16, "email": "hello@trappist.app", "status": "ok", "windows": window, "fetchedAt": now},
        ])
        rows = agentcat.cli_probe_provider_instances()
        yo = next(r for r in rows if r["label"].endswith("yo**"))
        self.assertEqual(yo["id"], agentcat.provider_instance_id("codex", "native:acct-yo"))
        self.assertEqual(yo["identityConfidence"], "native_account_id")
        self.assertEqual(yo["syncIdentity"], agentcat.provider_sync_identity("codex", "acct-yo"))
        # Without an account id the row stays a local, unverified stream.
        tr = next(r for r in rows if r["label"].endswith("tr**"))
        self.assertEqual(tr["identityConfidence"], "cli_reported")
        self.assertNotIn("syncIdentity", tr)

    def test_two_homes_on_one_account_yield_one_row(self):
        now = int(time.time())
        window = [{"id": "claude:7d", "label": "7d", "windowDurationMins": 10080, "usedPercent": 34.0, "remainingPercent": 66.0, "primary": True}]
        self._write([
            {"provider": "claude", "homeKey": "a" * 16, "email": "yo@gmail.com", "accountID": "acct-1", "status": "ok", "windows": window, "fetchedAt": now - 3600},
            {"provider": "claude", "homeKey": "b" * 16, "email": "yo@gmail.com", "accountID": "acct-1", "status": "ok", "windows": window, "fetchedAt": now},
        ])
        rows = agentcat.cli_probe_provider_instances()
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["limits"]["stale"])

    def test_live_reading_of_the_same_account_beats_numbers_kept_from_a_failed_check(self):
        now = int(time.time())
        week = lambda used: [{"id": "codex:p", "label": "7d", "windowDurationMins": 10080, "usedPercent": used,
                              "remainingPercent": 100.0 - used, "primary": True}]
        self._write([
            {"provider": "codex", "homeKey": "a" * 16, "email": "yo@gmail.com", "accountID": "acct-a", "status": "ok",
             "windows": week(10.0), "fetchedAt": now},
            {"provider": "codex", "homeKey": "b" * 16, "email": "hello@trappist.app", "accountID": "acct-b", "status": "ok",
             "windows": week(20.0), "fetchedAt": now - 60, "lastFailure": {"reason": "cli_failed", "at": now}},
        ])
        ident = lambda account: agentcat.provider_instance_id("codex", f"native:{account}")
        borrowed = [{"id": ident(account), "providerID": "codex", "label": "Codex · AB12",
                     "limits": {"stale": False, "quotas": [{"id": "codex:7d", "usedPercent": used}]}}
                    for account, used in (("acct-a", 99.0), ("acct-b", 33.0), ("acct-other", 77.0))]
        with patch.object(agentcat, "codex_provider_instances_with_completeness", return_value=(borrowed, True)):
            rows, _ = agentcat.provider_instances_snapshot_with_completeness({})
        used = {row["id"]: row["limits"]["quotas"][0]["usedPercent"] for row in rows}
        # A's own fresh answer stays. B gets its own live number. No third row appears.
        self.assertEqual(used, {ident("acct-a"): 10.0, ident("acct-b"): 33.0})
        self.assertEqual(next(r for r in rows if r["id"] == ident("acct-b"))["account"]["email"], "hello@trappist.app")
        # With nothing live, the kept numbers show, marked old.
        with patch.object(agentcat, "codex_provider_instances_with_completeness", return_value=([], True)):
            rows, _ = agentcat.provider_instances_snapshot_with_completeness({})
        kept = next(r for r in rows if r["id"] == ident("acct-b"))["limits"]
        self.assertEqual((kept["quotas"][0]["usedPercent"], kept["stale"], kept["reason"]), (20.0, True, "cli_probe_stale"))

    def test_the_same_account_never_appears_twice(self):
        # A failed row and an inventory row share one id; repeated ids crashed the Mac dashboard.
        self._write([{"provider": "codex", "homeKey": "a" * 16, "email": "yo@gmail.com", "accountID": "acct-a", "status": "error",
                      "reason": "usage_unavailable", "windows": [], "fetchedAt": int(time.time())}])
        ident = agentcat.provider_instance_id("codex", "native:acct-a")
        live = {"id": ident, "providerID": "codex", "limits": {"stale": False, "quotas": [{"usedPercent": 5}]}}
        with patch.object(agentcat, "codex_provider_instances_with_completeness", return_value=([live], True)):
            rows, _ = agentcat.provider_instances_snapshot_with_completeness({})
        self.assertEqual([r["id"] for r in rows], [ident])
        self.assertEqual(rows[0]["limits"]["quotas"], [{"usedPercent": 5}])

    def test_orca_is_not_started_for_rows_that_would_be_dropped(self):
        self._write([{"provider": "claude", "homeKey": "a" * 16, "email": "yo@gmail.com", "status": "ok", "fetchedAt": int(time.time()),
                      "windows": [{"id": "claude:7d", "windowDurationMins": 10080, "usedPercent": 1.0, "remainingPercent": 99.0}]}])
        with patch.object(agentcat, "orca_claude_provider_instances", side_effect=AssertionError("unused bridge")):
            rows, _ = agentcat.provider_instances_snapshot_with_completeness({})
        self.assertEqual([r["providerID"] for r in rows if r["providerID"] == "claude"], ["claude"])

    def test_old_or_failed_rows_are_stale_and_do_not_replace(self):
        old = int(time.time()) - 3600
        self._write([
            {"provider": "kimi", "homeKey": "c" * 16, "email": None, "status": "error", "reason": "cli_login_expired", "windows": [], "fetchedAt": old},
            {"provider": "grok", "homeKey": "d" * 16, "email": None, "status": "ok",
             "windows": [{"id": "grok:7d", "windowDurationMins": 10080, "usedPercent": 33.0, "remainingPercent": 67.0}], "fetchedAt": old},
        ])
        rows = agentcat.cli_probe_provider_instances()
        kimi = next(r for r in rows if r["providerID"] == "kimi")
        grok = next(r for r in rows if r["providerID"] == "grok")
        self.assertEqual(kimi["limits"]["reason"], "cli_login_expired")
        self.assertTrue(kimi["limits"]["stale"])
        self.assertTrue(grok["limits"]["stale"])
        self.assertEqual(grok["limits"]["reason"], "cli_probe_stale")
        self.assertNotIn("/", json.dumps(rows).replace("://", ""))


class CreditProbeTests(unittest.TestCase):
    def test_auggie_meter_from_included_credits(self):
        row = cli_probe.parse_auggie_status({"planName": "Developer", "amountRemaining": "25", "amountIncludedPerCycle": "100",
                                             "billingCycleEndDate": "2026-10-24T12:52:37Z"})
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["windows"][0]["remainingPercent"], 25.0)
        self.assertEqual(row["balances"], {"remainingUsd": 25.0, "includedUsd": 100.0})
        self.assertEqual(row["billing"], {"renewsAt": "2026-10-24T12:52:37Z", "estimated": False})

    def test_auggie_free_plan_has_no_meter(self):
        row = cli_probe.parse_auggie_status({"planName": "Free Plan", "amountRemaining": "0", "amountIncludedPerCycle": "0"})
        self.assertEqual(row["reason"], "not_subscribed")
        self.assertNotIn("windows", row)

    def test_amp_balance_and_account(self):
        text = "Signed in as someone@example.com\n**Individual credits:** $12.50 remaining - https://ampcode.com/settings\n"
        row = cli_probe.parse_amp_usage(text)
        self.assertEqual(row["balances"], {"remainingUsd": 12.5})
        self.assertEqual(row["email"], "someone@example.com")
        self.assertEqual(cli_probe.parse_amp_usage("Not signed in")["reason"], "usage_unavailable")

    def test_credit_probes_use_module_home_when_platform_home_fails(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli_probe, "HOME", Path(tmp)), patch.object(
                Path, "home", side_effect=RuntimeError("home unavailable")):
            for probe, relative in ((cli_probe.probe_auggie, ".augment"), (cli_probe.probe_amp, ".amp")):
                row = probe("fixture", lambda args, **kw: subprocess.CompletedProcess(args, 1, stdout=""))
                self.assertEqual(row["homeKey"], cli_probe.home_key(Path(tmp) / relative))

    def test_probe_runs_only_the_read_only_account_command(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args[1:])
            return subprocess.CompletedProcess(args, 0, stdout='{"planName":"Free Plan","amountRemaining":"0","amountIncludedPerCycle":"0"}', stderr="")
        cli_probe.probe_auggie("/bin/auggie", run)
        self.assertEqual(calls, [["account", "status", "--json"]])

    def test_balance_only_row_is_live(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp, patch.object(agentcat, "CLI_PROBE_CACHE", Path(tmp) / "cache.json"):
            (Path(tmp) / "cache.json").write_text(json.dumps({"results": [
                {"provider": "amp", "homeKey": "e" * 16, "email": "someone@example.com", "status": "ok",
                 "windows": [], "balances": {"remainingUsd": 3.0}, "fetchedAt": now}]}))
            amp = agentcat.cli_probe_provider_instances()[0]
        self.assertEqual(amp["label"], "Amp · ex**")
        self.assertEqual(amp["status"], "connected")
        self.assertFalse(amp["limits"]["stale"])
        self.assertEqual(amp["balances"], {"remainingUsd": 3.0})

    def test_copilot_row_exposes_local_handle_without_unmasking_sync_label(self):
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp, patch.object(agentcat, "CLI_PROBE_CACHE", Path(tmp) / "cache.json"):
            (Path(tmp) / "cache.json").write_text(json.dumps({"results": [
                {"provider": "copilot", "homeKey": "f" * 16, "accountID": "yong076", "plan": "individual",
                 "status": "ok", "windows": [], "fetchedAt": now}]}))
            copilot = agentcat.cli_probe_provider_instances()[0]
        self.assertEqual(copilot["label"], "Copilot · yo**")
        self.assertEqual(copilot["account"], {"handle": "yong076", "plan": "individual"})

    def test_claude_passes_include_spend_credits_and_codex_forwards_credit_units(self):
        parsed = cli_probe.parse_claude_passes({
            "cedar_ember": {"eligible": True, "at_limit": True, "grants": [{"resets_left": 2, "usable_now": True, "label": "Fable reset"}]},
            "extra_usage": {"is_enabled": False, "monthly_limit": 5000, "used_credits": 0.0, "decimal_places": 2, "disabled_reason": "out_of_credits"},
            "spend": {"enabled": False, "disabled_reason": "out_of_credits", "balance": None},
        })
        self.assertEqual(parsed["available"], 2)
        self.assertEqual(parsed["balances"], {"remainingUsd": 0.0, "creditsExhausted": 1.0})
        self.assertIs(parsed["extraUsageEnabled"], False)

        class FakeServer:
            def __init__(self, _home): pass
            def start(self): pass
            def close(self): pass
            def account(self): return {"email": "dev@example.com", "planType": "prolite"}
            def usage(self):
                return {
                    "windows": [{"id": "codex:primary", "limitID": "codex", "primary": True, "usedPercent": 63.0, "windowDurationMins": 10080, "resetsAt": 1800000000}],
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "52050.31"},
                }

        with tempfile.TemporaryDirectory() as tmp:
            codex_row = cli_probe.probe_codex_home(Path(tmp), FakeServer)
        self.assertEqual(codex_row["balances"], {"creditUnits": 52050.31})

    def test_antigravity_merges_active_gemini_5h_and_skips_disabled_3p_5h(self):
        summary = {
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [
                    {"bucketId": "3p-weekly", "window": "weekly", "resetTime": "2026-11-21T04:49:56Z", "remainingFraction": 0},
                    {"bucketId": "3p-5h", "window": "5h", "resetTime": "2026-11-16T13:25:24Z", "disabled": True, "remainingFraction": 0.0038},
                ],
            }]
        }
        quota = {
            "buckets": [
                {"modelId": "gemini-2.5-pro", "resetTime": "2026-11-16T16:04:07Z", "remainingFraction": 1.0},
                {"modelId": "claude-opus-5-5-high", "resetTime": "2026-11-21T04:49:56Z", "remainingFraction": 0},
            ]
        }
        windows = cli_probe.parse_antigravity_quota_summary(summary, quota)
        by_id = {w["id"]: w for w in windows}
        self.assertNotIn("antigravity:3p-5h", by_id)
        self.assertEqual(by_id["antigravity:3p-weekly"]["remainingPercent"], 0.0)
        self.assertEqual(by_id["antigravity:gemini-5h"]["windowDurationMins"], 300)
        self.assertEqual(by_id["antigravity:gemini-5h"]["remainingPercent"], 100.0)
        self.assertEqual(by_id["antigravity:model:gemini-2.5-pro"]["model"], "Gemini")

    def test_cursor_probe_reads_weekly_ultra_quota_without_refreshing(self):
        about_out = json.dumps({"subscriptionTier": "Ultra", "userEmail": "yong@example.com"})
        run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=about_out, stderr="")
        fetcher = lambda _tok: (
            {"planInfo": {"planName": "Ultra", "billingCycleEnd": "1797262421516", "includedUsagePeriod": "INCLUDED_USAGE_PERIOD_WEEKLY", "includedUsageResetsAt": "1795275297783"}},
            {"planUsage": {"totalPercentUsed": 38.0, "autoPercentUsed": 38.0}},
            {"individualUsage": {"onDemand": {"enabled": True, "remaining": 1250}}},
        )
        with tempfile.TemporaryDirectory() as tmp:
            row = cli_probe.probe_cursor("/bin/cursor-agent", Path(tmp), run=run, token_reader=lambda: "tok", fetcher=fetcher)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["email"], "yong@example.com")
        self.assertEqual(row["plan"], "Ultra")
        self.assertEqual(row["windows"][0]["windowDurationMins"], 10080)
        self.assertEqual(row["windows"][0]["remainingPercent"], 62.0)
        self.assertEqual(row["balances"], {"remainingUsd": 12.5})


class CliSurfaceTests(unittest.TestCase):
    def test_cli_has_no_reset_pass_command(self):
        # Reset passes are display and hand-off only; no command may spend one.
        parser = agentcat.build_parser()
        commands = next(a for a in parser._actions if isinstance(a, agentcat.argparse._SubParsersAction)).choices
        self.assertNotIn("codex", commands)
        self.assertFalse(any("reset-credit" in name for name in commands))


if __name__ == "__main__":
    unittest.main()
