"""TRA-2762: Codex and Gemini limits carry a reason whenever they are not_configured.

App 26.41.9 shows no recovery for a reasonless not_configured (agents without a quota
source). Codex and Gemini used to send that same shape both when the CLI was logged out
and when an authenticated account simply had no quota, so a logged-out Codex lost its
"sign in" prompt. Logged out is now token_missing; no quota is not_applicable.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

from tests.sandbox import assert_sandboxed, redirect_module_paths, restore_module_paths


REPO_ROOT = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("agentcat_module_tra2762", str(REPO_ROOT / "bin" / "agentcat"))
SPEC = importlib.util.spec_from_loader("agentcat_module_tra2762", LOADER)
agentcat = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(agentcat)


class LimitReasonTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.agentcat_home = root / "agentcat"
        self.home.mkdir()
        self.agentcat_home.mkdir()
        self.old_paths = redirect_module_paths(agentcat, self.home, self.agentcat_home)
        assert_sandboxed(agentcat, self.home, self.agentcat_home)
        self.env = patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        self.env.start()
        for name in ("GOOGLE_GENAI_USE_GCA", "GOOGLE_GENAI_USE_VERTEXAI", "GEMINI_API_KEY", "GEMINI_CLI_HOME"):
            os.environ.pop(name, None)
        self.network = patch.object(
            agentcat.urllib.request,
            "urlopen",
            side_effect=AssertionError("network must be mocked in TRA-2762 tests"),
        )
        self.network.start()

    def tearDown(self):
        self.network.stop()
        self.env.stop()
        restore_module_paths(agentcat, self.old_paths)
        self.tmp.cleanup()


class CodexLimitReasonTests(LimitReasonTestCase):
    def test_logged_out_codex_home_needs_a_login(self):
        with patch.object(agentcat, "read_codex_auth", return_value=None):
            limits = agentcat.codex_live_limits(force=True)
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "token_missing")

    def test_half_written_auth_file_is_not_a_sign_out(self):
        home = self.home / ".codex"
        home.mkdir()
        (home / "auth.json").write_text('{"tokens": {"acc', encoding="utf-8")
        with patch.object(agentcat, "active_codex_home", return_value=home):
            limits = agentcat.codex_live_limits(force=True)
        self.assertEqual(limits["status"], "not_configured")
        self.assertIsNone(limits.get("reason"))

    def codex_home(self):
        home = self.home / ".codex"
        home.mkdir(exist_ok=True)
        return home

    def test_keyring_store_without_auth_file_is_not_a_sign_out(self):
        home = self.codex_home()
        (home / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n', encoding="utf-8")
        self.assertEqual(agentcat.codex_local_login(home), (None, None))

    def test_quoted_keyring_key_or_unreadable_config_is_not_a_sign_out(self):
        home = self.codex_home()
        (home / "config.toml").write_text('"cli_auth_credentials_store" = "auto"\n', encoding="utf-8")
        self.assertEqual(agentcat.codex_local_login(home), (None, None))
        (home / "config.toml").write_bytes(b"\xff\xfe\x00")
        self.assertEqual(agentcat.codex_local_login(home), (None, None))

    def test_only_a_plain_file_store_proves_a_sign_out(self):
        home = self.codex_home()
        for value, reason in (('"""keyring"""', None), ('"file" # default', "token_missing")):
            (home / "config.toml").write_text("cli_auth_credentials_store = " + value + "\n", encoding="utf-8")
            self.assertEqual(agentcat.codex_local_login(home), (None, reason), value)

    def test_background_refresh_keeps_the_api_key_reason(self):
        home = self.codex_home()
        (home / "auth.json").write_text('{"OPENAI_API_KEY": "sk-test"}', encoding="utf-8")
        with patch.object(agentcat, "active_codex_home", return_value=home):
            limits = agentcat.background_live_limits("codex", agentcat.codex_live_limits)
        self.assertEqual(limits["reason"], "not_applicable")

    def test_default_snapshot_says_a_logged_out_codex_needs_a_login(self):
        with patch.object(agentcat, "active_codex_home", return_value=self.codex_home()):
            limits = agentcat.runtime_limits()["codex"]
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "token_missing")

    def test_default_snapshot_stays_reasonless_without_codex(self):
        with patch.object(agentcat, "active_codex_home", return_value=self.home / "absent"):
            limits = agentcat.runtime_limits()["codex"]
        self.assertIsNone(limits.get("reason"))

    def test_expired_login_is_not_hidden_by_a_cached_no_quota_answer(self):
        key = "codex:test-stale"
        agentcat.write_live_limits_cache(key, agentcat.codex_limits_from_usage_response({}))
        error = agentcat.urllib.error.HTTPError("u", 401, "Unauthorized", None, None)
        with patch.object(agentcat, "codex_usage_request", side_effect=error):
            limits = agentcat.codex_live_limits_for_auth({"tokens": {"access_token": "t"}}, key, force=True)
        self.assertEqual(limits["reason"], "cli_login_expired")

    def test_auth_without_an_access_token_needs_a_login(self):
        limits = agentcat.codex_live_limits_for_auth({"tokens": {}}, "codex:test-no-token", force=True)
        self.assertEqual(limits["reason"], "token_missing")

    def test_api_key_login_has_no_subscription_quota(self):
        limits = agentcat.codex_live_limits_for_auth({"OPENAI_API_KEY": "sk-test"}, "codex:test-api-key", force=True)
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "not_applicable")

    def test_authenticated_usage_without_quota_or_plan_is_not_applicable(self):
        limits = agentcat.codex_limits_from_usage_response({})
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "not_applicable")


class ProbeMergeTests(LimitReasonTestCase):
    def merged_reason(self, probe_reason):
        def row(reason, plan=None):
            return {"id": "codex:a", "providerID": "codex", "limits": {"reason": reason, "quotas": [], "planType": plan}}
        with patch.object(agentcat, "codex_provider_instances_with_completeness",
                          return_value=([row("not_applicable")], True)), \
                patch.object(agentcat, "cli_probe_provider_instances", return_value=[row(probe_reason, "plus")]), \
                patch.object(agentcat, "orca_claude_provider_instances", return_value=[]):
            rows, _complete = agentcat.provider_instances_snapshot_with_completeness({})
        self.assertEqual([r["limits"].get("planType") for r in rows], ["plus"])
        return [r["limits"]["reason"] for r in rows]

    def test_an_empty_probe_keeps_the_no_quota_answer(self):
        self.assertEqual(self.merged_reason("usage_unavailable"), ["not_applicable"])

    def test_an_ended_login_still_wins(self):
        self.assertEqual(self.merged_reason("cli_login_expired"), ["cli_login_expired"])


class GeminiLimitReasonTests(LimitReasonTestCase):
    def write_settings(self, selected_type):
        path = self.home / ".gemini" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"security": {"auth": {"selectedType": selected_type}}}), encoding="utf-8")

    def test_api_key_auth_has_no_code_assist_quota(self):
        self.write_settings("gemini-api-key")
        limits = agentcat.gemini_live_limits(force=True)
        self.assertEqual(limits["reason"], "not_applicable")

    def test_oauth_without_a_token_needs_a_login(self):
        self.write_settings("oauth-personal")
        with patch.object(agentcat, "gemini_access_token", return_value=None):
            limits = agentcat.gemini_live_limits(force=True)
        self.assertEqual(limits["reason"], "token_missing")

    def test_half_written_oauth_file_is_not_a_sign_out(self):
        self.write_settings("oauth-personal")
        (self.home / ".gemini" / "oauth_creds.json").write_text('{"access_', encoding="utf-8")
        limits = agentcat.gemini_live_limits(force=True)
        self.assertEqual(limits["status"], "not_configured")
        self.assertIsNone(limits.get("reason"))

    def test_default_snapshot_says_a_logged_out_gemini_needs_a_login(self):
        self.write_settings("oauth-personal")
        self.assertEqual(agentcat.runtime_limits()["gemini"]["reason"], "token_missing")

    def test_antigravity_settings_alone_say_nothing_about_gemini(self):
        path = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}), encoding="utf-8")
        self.assertIsNone(agentcat.runtime_limits()["gemini"].get("reason"))

    def test_half_written_gemini_settings_do_not_borrow_antigravity_ones(self):
        self.write_settings("oauth-personal")
        (self.home / ".gemini" / "settings.json").write_text("", encoding="utf-8")
        other = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"selectedAuthType": "oauth-personal"}), encoding="utf-8")
        self.assertIsNone(agentcat.gemini_local_login_reason())

    def test_api_key_in_the_environment_needs_no_settings_file(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "k"}):
            self.assertEqual(agentcat.gemini_local_login_reason(), "not_applicable")

    def test_a_separate_gemini_profile_is_not_judged_by_the_default_home(self):
        self.write_settings("oauth-personal")
        with patch.dict(os.environ, {"GEMINI_CLI_HOME": str(self.home / "profile")}):
            self.assertIsNone(agentcat.gemini_local_login_reason())

    def test_gemini_never_set_up_stays_reasonless(self):
        with patch.object(agentcat, "read_gemini_auth_type", return_value=None):
            limits = agentcat.gemini_live_limits(force=True)
        self.assertEqual(limits["status"], "not_configured")
        self.assertIsNone(limits.get("reason"))

    def test_authenticated_quota_without_buckets_is_not_applicable(self):
        limits = agentcat.gemini_limits_from_quota_response({})
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "not_applicable")


if __name__ == "__main__":
    unittest.main()
