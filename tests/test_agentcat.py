import importlib.util
import io
import os
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import unittest
from contextlib import closing, redirect_stdout
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import List
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sandbox import assert_sandboxed, redirect_module_paths, restore_module_paths


REPO_ROOT = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("agentcat_module", str(REPO_ROOT / "bin" / "agentcat"))
SPEC = importlib.util.spec_from_loader("agentcat_module", LOADER)
agentcat = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(agentcat)


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_uint_field(number: int, value: int) -> bytes:
    return _encode_varint(number << 3) + _encode_varint(value)


def _pb_bytes_field(number: int, value: bytes) -> bytes:
    return _encode_varint((number << 3) | 2) + _encode_varint(len(value)) + value


def _antigravity_fixture_blob(
    *,
    timestamp: int,
    input_tokens: int = 100,
    output_tokens: int = 30,
    cache_tokens: int = 7,
    thought_tokens: int = 5,
    model: str = "gemini-3-pro-high",
) -> bytes:
    usage = b"".join(
        (
            _pb_uint_field(1, cache_tokens),
            _pb_uint_field(2, input_tokens),
            _pb_uint_field(3, output_tokens),
            _pb_uint_field(9, thought_tokens),
        )
    )
    timestamp_message = _pb_uint_field(1, timestamp)
    generation = _pb_bytes_field(4, timestamp_message)
    message = b"".join(
        (
            _pb_bytes_field(4, usage),
            _pb_bytes_field(9, generation),
            _pb_bytes_field(21, model.encode("utf-8")),
        )
    )
    return _pb_bytes_field(1, message)


class AgentCatConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        home = self.root / "home"
        agentcat_home = self.root / "agentcat"
        home.mkdir()
        agentcat_home.mkdir()
        self.old_paths = redirect_module_paths(agentcat, home, agentcat_home)
        assert_sandboxed(agentcat, home, agentcat_home)
        self.old_paths.update({
            "_GEMINI_CACHE_KEY": agentcat._GEMINI_CACHE_KEY,
            "_GEMINI_CACHE_VALUE": agentcat._GEMINI_CACHE_VALUE,
            "_GEMINI_CACHE_LOADED_AT": agentcat._GEMINI_CACHE_LOADED_AT,
        })
        agentcat._GEMINI_CACHE_KEY = None
        agentcat._GEMINI_CACHE_VALUE = None
        agentcat._GEMINI_CACHE_LOADED_AT = 0.0
        self.env_patch = patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        for key in (
            "AGENTCAT_HOME",
            "CLAUDE_CONFIG_DIR",
            "CODEX_HOME",
            "GEMINI_CLI_HOME",
            "GROK_HOME",
            "KIMI_HOME",
        ):
            os.environ.pop(key, None)
        original_check_output = agentcat.subprocess.check_output

        def sandboxed_check_output(command, *args, **kwargs):
            if command and str(command[0]).endswith("security"):
                raise agentcat.subprocess.CalledProcessError(44, command)
            return original_check_output(command, *args, **kwargs)

        self.keychain_patch = patch.object(
            agentcat.subprocess,
            "check_output",
            side_effect=sandboxed_check_output,
        )
        self.keychain_patch.start()

    def tearDown(self) -> None:
        self.keychain_patch.stop()
        self.env_patch.stop()
        restore_module_paths(agentcat, self.old_paths)
        self.tmp.cleanup()

    def test_percent_parser_clamps_and_rejects_invalid_values(self) -> None:
        self.assertEqual(agentcat.float_percent("12.5%"), 12.5)
        self.assertEqual(agentcat.float_percent(140), 100.0)
        self.assertEqual(agentcat.float_percent(-8), 0.0)
        self.assertIsNone(agentcat.float_percent(True))
        self.assertIsNone(agentcat.float_percent("nope"))

    def test_normalize_limits_accepts_aliases(self) -> None:
        limits = agentcat.normalize_limits(
            {
                "week": "1,000",
                "monthly_token_limit": "2000",
                "contextWindow": 3000,
            }
        )

        self.assertEqual(limits["status"], "ok")
        self.assertEqual(limits["weeklyTokens"], 1000)
        self.assertEqual(limits["monthlyTokens"], 2000)
        self.assertEqual(limits["sessionTokens"], 3000)

    def test_merge_limits_prefers_configured_caps_and_keeps_runtime_percent(self) -> None:
        configured = agentcat.normalize_limits({"week": 1000, "session": 2000})
        detected = agentcat.empty_limits(status="auto")
        detected["weeklyUsedPercent"] = 13.0
        detected["shortUsedPercent"] = 8.0
        detected["sessionTokens"] = 128000
        detected["quotas"] = [
            {
                "id": "codex:7d",
                "label": "7일",
                "usedPercent": 13.0,
                "remainingPercent": 87.0,
            }
        ]

        merged = agentcat.merge_limits(configured, detected)

        self.assertEqual(merged["status"], "ok")
        self.assertEqual(merged["weeklyTokens"], 1000)
        self.assertEqual(merged["sessionTokens"], 2000)
        self.assertEqual(merged["weeklyUsedPercent"], 13.0)
        self.assertEqual(merged["shortUsedPercent"], 8.0)
        self.assertEqual(merged["quotas"][0]["remainingPercent"], 87.0)

    def test_connector_config_round_trips_desktop_apps_and_provider_enabled(self) -> None:
        app_path = self.root / "Applications" / "Claude.app"
        (app_path / "Contents").mkdir(parents=True)
        data_root = agentcat.HOME / "Library" / "Application Support" / "Claude"
        data_root.mkdir(parents=True)
        (data_root / "usage.json").write_text("{}", encoding="utf-8")

        result = agentcat.merge_connector_config_payload(
            {
                "providers": {
                    "claude": {"enabled": False, "limits": {"week": 1000}},
                },
                "desktopApps": {
                    "claude": {"path": str(app_path)},
                },
            }
        )

        self.assertFalse(result["providers"]["claude"]["enabled"])
        self.assertEqual(result["providers"]["claude"]["limits"]["week"], 1000)
        claude_app = result["desktopApps"]["claude"]
        self.assertEqual(claude_app["path"], str(app_path))
        self.assertTrue(claude_app["configured"])
        self.assertEqual(claude_app["status"], "ok")
        self.assertEqual(claude_app["readableFiles"], 1)
        self.assertEqual(claude_app["usageImport"], "allowlisted_usage")

    def test_connector_config_rejects_relative_desktop_app_paths(self) -> None:
        with self.assertRaises(ValueError):
            agentcat.merge_connector_config_payload(
                {"desktopApps": {"codex": {"path": "Codex.app"}}}
            )

    def test_codex_chatgpt_host_is_detected_without_creating_second_provider(self) -> None:
        app_path = self.root / "home" / "Applications" / "ChatGPT.app"
        info = app_path / "Contents" / "Info.plist"
        info.parent.mkdir(parents=True)
        info.write_text(
            "<?xml version=\"1.0\"?><plist><dict>"
            "<key>CFBundleIdentifier</key><string>com.openai.chat</string>"
            "</dict></plist>",
            encoding="utf-8",
        )
        data_root = self.root / "home" / "Library" / "Application Support" / "com.openai.chat"
        data_root.mkdir(parents=True)
        (data_root / "metadata.json").write_text("{}", encoding="utf-8")

        source = agentcat.desktop_app_source_snapshot(
            "codex", {"desktopApps": {"codex": {"path": str(app_path)}}}
        )

        self.assertEqual(source["path"], str(app_path))
        self.assertEqual(source["bundleId"], "com.openai.chat")
        self.assertEqual(source["hostApp"], "ChatGPT")
        self.assertEqual(source["provider"], "codex")
        self.assertEqual(source["usageImport"], "metadata_only")
        self.assertFalse(source["tokensIncluded"])
        self.assertEqual(source["status"], "installed_no_data")

    def test_build_snapshot_skips_disabled_provider_and_exposes_desktop_apps(self) -> None:
        app_path = self.root / "Applications" / "Codex.app"
        app_path.mkdir(parents=True)
        agentcat.write_agentcat_settings(
            {
                "providers": {"codex": {"enabled": False}},
                "desktopApps": {"codex": {"path": str(app_path)}},
            }
        )

        with patch.object(agentcat, "codex_snapshot", side_effect=AssertionError("codex should be skipped")), \
             patch.object(agentcat, "claude_snapshot", return_value={"status": "ok", "tokens": {}, "models": {}}), \
             patch.object(agentcat, "gemini_snapshot", return_value={"status": "ok", "tokens": {}, "models": {}}), \
             patch.object(agentcat, "opencode_snapshot", return_value={"status": "ok", "tokens": {}, "models": {}}), \
             patch.object(agentcat, "copilot_snapshot", return_value={"status": "ok", "tokens": {}, "models": {}}):
            snapshot = agentcat.build_snapshot()

        self.assertEqual(snapshot["providers"]["codex"]["status"], "disabled")
        self.assertIn("desktopApps", snapshot)
        self.assertEqual(snapshot["desktopApps"]["codex"]["status"], "installed_no_data")
        self.assertEqual(snapshot["providers"]["codex"]["desktopApp"]["path"], "Codex.app")
        self.assertEqual(agentcat.connector_config_payload()["desktopApps"]["codex"]["path"], str(app_path))
        self.assertEqual(snapshot["providers"]["gemini"]["usageCoverage"]["status"], "no_token_events_yet")
        self.assertEqual(snapshot["providers"]["opencode"]["usageCoverage"]["status"], "no_token_events_yet")
        self.assertEqual(snapshot["providers"]["copilot"]["usageCoverage"]["status"], "no_token_events_yet")

    def test_codex_usage_api_payload_builds_remaining_quota_entries(self) -> None:
        limits = agentcat.codex_limits_from_usage_response(
            {
                "plan_type": "pro",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    "primary_window": {
                        "used_percent": 3,
                        "reset_at": 1770000100,
                        "limit_window_seconds": 18000,
                    },
                    "secondary_window": {
                        "used_percent": 18,
                        "reset_at": 1770000200,
                        "limit_window_seconds": 604800,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "GPT-5.3-Codex-Spark",
                        "rate_limit": {
                            "primary_window": {"used_percent": 0, "reset_at": 1770000300},
                        },
                    }
                ],
                "credits": {
                    "balance": "0",
                    "has_credits": False,
                    "unlimited": False,
                    "overage_limit_reached": False,
                    "approx_cloud_messages": [2, 3],
                    "approx_local_messages": [7],
                },
                "rate_limit_reset_credits": {"available_count": 1},
                "rate_limit_reached_type": {"type": "rate_limit_reached"},
                "spend_control": {"reached": False},
            }
        )

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["planType"], "pro")
        self.assertEqual(limits["shortUsedPercent"], 3.0)
        self.assertEqual(limits["weeklyUsedPercent"], 18.0)
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 97.0)
        self.assertEqual(limits["quotas"][1]["remainingPercent"], 82.0)
        self.assertEqual(limits["quotas"][2]["remainingPercent"], 100.0)
        self.assertEqual(limits["rateLimitAllowed"], True)
        self.assertEqual(limits["rateLimitReached"], False)
        self.assertEqual(limits["rateLimitReachedType"], "rate_limit_reached")
        self.assertEqual(limits["resetCreditsAvailable"], 1)
        self.assertEqual(limits["spendControlReached"], False)
        self.assertEqual(limits["codexCredits"]["approxCloudMessages"], 5)
        self.assertEqual(limits["codexCredits"]["approxLocalMessages"], 7)
        self.assertEqual(limits["codexCredits"]["hasCredits"], False)

    def test_codex_reset_credit_details_are_sanitized(self) -> None:
        limits = {}
        agentcat.merge_codex_reset_credit_details(
            limits,
            {
                "available_count": 2,
                "credits": [
                    {
                        "id": "secret-credit-id",
                        "profile_user_id": "friend-user-id",
                        "profile_image_url": "https://example.test/avatar.png",
                        "status": "available",
                        "title": "One rate limit reset",
                        "description": "Ready to redeem",
                        "reset_type": "rate_limit",
                        "expires_at": "2026-07-01T00:00:00Z",
                    }
                ],
            },
        )

        self.assertEqual(limits["resetCreditsAvailable"], 2)
        self.assertEqual(limits["resetCredits"][0]["status"], "available")
        self.assertEqual(limits["resetCredits"][0]["title"], "One rate limit reset")
        self.assertEqual(limits["resetCredits"][0]["id"], "secret-credit-id")
        self.assertNotIn("profile_user_id", limits["resetCredits"][0])
        self.assertNotIn("profile_image_url", limits["resetCredits"][0])

    def test_codex_weekly_only_primary_window_is_not_labeled_five_hours(self) -> None:
        limits = agentcat.codex_limits_from_usage_response(
            {
                "plan_type": "pro",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 24,
                        "reset_at": 1770000000,
                        "limit_window_seconds": 604800,
                    }
                },
            }
        )

        self.assertEqual([quota["id"] for quota in limits["quotas"]], ["codex:7d"])
        self.assertEqual(limits["quotas"][0]["label"], "7일")
        self.assertEqual(limits["quotas"][0]["window"], "7d")
        self.assertIsNone(limits["shortUsedPercent"])
        self.assertEqual(limits["weeklyUsedPercent"], 24.0)

    def test_codex_cache_rekeys_stale_daily_bucket_without_calling_it_weekly(self) -> None:
        cached = agentcat.empty_limits(status="auto")
        cached["weeklyUsedPercent"] = 24.0
        cached["quotas"] = [
            {
                "id": "codex:7d",
                "label": "7일",
                "window": "24h",
                "usedPercent": 24.0,
                "remainingPercent": 76.0,
                "resetAt": 1770000000,
            }
        ]

        sanitized = agentcat.sanitize_codex_cached_limits(cached)

        self.assertEqual(sanitized["quotas"][0]["id"], "codex:1d")
        self.assertEqual(sanitized["quotas"][0]["label"], "1일")
        self.assertIsNone(sanitized["shortUsedPercent"])
        self.assertIsNone(sanitized["weeklyUsedPercent"])

    def test_codex_cache_relabels_pre_hotfix_weekly_primary(self) -> None:
        cached = agentcat.empty_limits(status="auto")
        cached["shortUsedPercent"] = 24.0
        cached["quotas"] = [
            {
                "id": "codex:5h",
                "label": "5시간",
                "window": "168h",
                "usedPercent": 24.0,
                "remainingPercent": 76.0,
                "resetAt": 1770000000,
            }
        ]

        sanitized = agentcat.sanitize_codex_cached_limits(cached)

        self.assertEqual(sanitized["quotas"][0]["id"], "codex:7d")
        self.assertEqual(sanitized["quotas"][0]["label"], "7일")
        self.assertIsNone(sanitized["shortUsedPercent"])
        self.assertEqual(sanitized["weeklyUsedPercent"], 24.0)

    def test_codex_live_limits_tries_wham_after_codex_403(self) -> None:
        (agentcat.HOME / ".codex").mkdir(parents=True)
        (agentcat.HOME / ".codex" / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": "access", "refresh_token": "refresh", "account_id": "acct"}}),
            encoding="utf-8",
        )

        def usage_side_effect(_access: str, _account: str, url: str) -> dict:
            if url.endswith("/codex/usage"):
                raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)
            return {
                "plan_type": "pro",
                "rate_limit": {"primary_window": {"used_percent": 20, "reset_at": 1770000000}},
                "rate_limit_reset_credits": {"available_count": 1},
                "credits": {"approx_cloud_messages": [0], "approx_local_messages": [0]},
            }

        with patch.object(agentcat, "CODEX_USAGE_URLS", ("https://chatgpt.com/backend-api/codex/usage", "https://chatgpt.com/backend-api/wham/usage")), \
            patch.object(agentcat, "codex_usage_request", side_effect=usage_side_effect), \
            patch.object(agentcat, "codex_reset_credits_request", return_value={"available_count": 2, "credits": []}):
            limits = agentcat.codex_live_limits()

        self.assertEqual(limits["source"], "https://chatgpt.com/backend-api/wham/usage")
        self.assertEqual(limits["resetCreditsAvailable"], 2)
        self.assertEqual(limits["codexCredits"]["approxCloudMessages"], 0)
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 80.0)
        self.assertNotIn("reason", limits)

    def _codex_unauthorized_network(self, requests: list):
        """urlopen stand-in: record every request and answer each with 401."""

        def fake_urlopen(request, *args, **kwargs):
            url = request.full_url if hasattr(request, "full_url") else str(request)
            method = request.get_method() if hasattr(request, "get_method") else "GET"
            requests.append((method, url))
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))

        return patch.object(agentcat.urllib.request, "urlopen", side_effect=fake_urlopen)

    def test_codex_401_never_refreshes_cli_grant_and_serves_stale_limits(self) -> None:
        # Rule R1: Codex rotates refresh tokens, so spending the CLI's refresh
        # token here would log the CLI out. A 401 must only read, never POST.
        self.assertFalse(hasattr(agentcat, "refresh_codex_access_token"))
        codex_home = agentcat.HOME / ".codex"
        codex_home.mkdir(parents=True)
        auth_path = codex_home / "auth.json"
        auth_path.write_text(
            json.dumps({"tokens": {"access_token": "expired", "refresh_token": "cli-owned", "account_id": "acct"}}),
            encoding="utf-8",
        )
        auth_before = auth_path.read_bytes()
        good = agentcat.codex_limits_from_usage_response(
            {"plan_type": "plus", "rate_limit": {"primary_window": {"used_percent": 30, "reset_at": 1770000000}}},
            source="https://chatgpt.com/backend-api/wham/usage",
        )
        agentcat.write_live_limits_cache(
            agentcat.codex_home_limits_cache_key(codex_home, agentcat.read_codex_auth(codex_home)), good
        )

        requests: list = []
        with self._codex_unauthorized_network(requests):
            limits = agentcat.codex_live_limits(force=True)

        self.assertEqual([method for method, _url in requests], ["GET"] * len(agentcat.CODEX_USAGE_URLS))
        self.assertEqual([url for _method, url in requests], list(agentcat.CODEX_USAGE_URLS))
        self.assertFalse(any("oauth" in url or "auth.openai.com" in url for _method, url in requests))
        self.assertEqual(auth_path.read_bytes(), auth_before)
        self.assertEqual(limits["reason"], "cli_login_expired")
        self.assertEqual(limits["liveErrorReason"], "cli_login_expired")
        self.assertTrue(limits["stale"])
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 70.0)

        # The next tick sits inside the error backoff: no network at all, and
        # the row is still labelled stale + cli_login_expired.
        requests.clear()
        with self._codex_unauthorized_network(requests):
            again = agentcat.codex_live_limits()
        self.assertEqual(requests, [])
        self.assertEqual(again["reason"], "cli_login_expired")
        self.assertTrue(again["stale"])
        self.assertEqual(again["quotas"][0]["remainingPercent"], 70.0)

    def test_codex_401_backoff_holds_even_when_forced_until_relogin(self) -> None:
        codex_home = agentcat.HOME / ".codex"
        codex_home.mkdir(parents=True)
        auth_path = codex_home / "auth.json"

        def write_token(token: str) -> None:
            auth_path.write_text(
                json.dumps({"tokens": {"access_token": token, "refresh_token": "cli-owned", "account_id": "acct"}}),
                encoding="utf-8",
            )

        write_token("expired")
        start = 1_800_000_000
        requests: list = []
        with self._codex_unauthorized_network(requests), patch.object(agentcat.time, "time", return_value=start):
            first = agentcat.codex_live_limits()
        self.assertEqual(first["reason"], "cli_login_expired")
        self.assertFalse([key for key in first if key.startswith("_")])
        sent = len(requests)
        self.assertGreater(sent, 0)

        # Inside the 5 min window the same expired token sends nothing, even
        # through the forced /v1/usage path.
        with self._codex_unauthorized_network(requests), patch.object(agentcat.time, "time", return_value=start + 299):
            held = agentcat.codex_live_limits(force=True)
        self.assertEqual(len(requests), sent)
        self.assertEqual(held["reason"], "cli_login_expired")
        self.assertFalse([key for key in held if key.startswith("_")])

        # After the window it retries once; the next window doubles.
        with self._codex_unauthorized_network(requests), patch.object(agentcat.time, "time", return_value=start + 301):
            agentcat.codex_live_limits()
        self.assertEqual(len(requests), 2 * sent)
        with self._codex_unauthorized_network(requests), patch.object(agentcat.time, "time", return_value=start + 301 + 599):
            agentcat.codex_live_limits()
        self.assertEqual(len(requests), 2 * sent)

        # The CLI refreshed its own login: the new token is tried at once.
        write_token("fresh-after-login")
        with self._codex_unauthorized_network(requests), patch.object(agentcat.time, "time", return_value=start + 302):
            agentcat.codex_live_limits()
        self.assertEqual(len(requests), 3 * sent)
        cache_text = agentcat.LIVE_LIMITS_CACHE.read_text(encoding="utf-8")
        self.assertNotIn("fresh-after-login", cache_text)
        self.assertNotIn('"expired"', cache_text)

    def test_codex_401_without_cache_reports_cli_login_expired(self) -> None:
        codex_home = agentcat.HOME / ".codex"
        codex_home.mkdir(parents=True)
        (codex_home / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": "expired", "refresh_token": "cli-owned", "account_id": "acct"}}),
            encoding="utf-8",
        )
        requests: list = []
        with self._codex_unauthorized_network(requests):
            limits = agentcat.codex_live_limits()
        self.assertTrue(all(method == "GET" for method, _url in requests))
        self.assertFalse(any("oauth" in url for _method, url in requests))
        self.assertEqual(limits["status"], "error")
        self.assertEqual(limits["reason"], "cli_login_expired")
        self.assertEqual(limits["quotas"], [])

    def test_codex_provider_instances_never_refresh_cli_homes_on_401(self) -> None:
        for name in (".codex", ".codex-work"):
            home = agentcat.HOME / name
            home.mkdir(parents=True)
            (home / "sessions").mkdir()
            (home / "config.toml").write_text('model_provider = "openai"\n')
            (home / "auth.json").write_text(
                json.dumps({"tokens": {"access_token": f"expired-{name}", "refresh_token": "cli-owned", "account_id": f"acct{name}"}}),
                encoding="utf-8",
            )
        requests: list = []
        with self._codex_unauthorized_network(requests), \
            patch.object(agentcat, "_codex_connections", return_value=[]), \
            patch.object(agentcat, "schedule_quota_refresh", side_effect=lambda provider, refresh, **kwargs: refresh()):
            instances = agentcat.codex_provider_instances()
        self.assertEqual(len(instances), 2)
        self.assertTrue(requests)
        self.assertTrue(all(method == "GET" for method, _url in requests))
        self.assertFalse(any("oauth" in url for _method, url in requests))
        self.assertEqual({row["limits"].get("reason") for row in instances}, {"cli_login_expired"})

    def test_claude_usage_api_payload_builds_weekly_and_monthly_remaining(self) -> None:
        limits = agentcat.claude_limits_from_usage_response(
            {
                "five_hour": {"utilization": 2.0, "resets_at": "2026-05-06T15:50:00Z"},
                "seven_day": {"utilization": 17.0, "resets_at": "2026-05-08T07:00:00Z"},
                "seven_day_sonnet": {"utilization": 5.0, "resets_at": "2026-05-08T07:00:00Z"},
                "seven_day_omelette": {"utilization": 57.0, "resets_at": "2026-05-08T07:00:00Z"},
                "extra_usage": {
                    "is_enabled": True,
                    "monthly_limit": 5000,
                    "used_credits": 1250,
                    "currency": "USD",
                },
            }
        )

        self.assertEqual(limits["shortUsedPercent"], 2.0)
        self.assertEqual(limits["weeklyUsedPercent"], 17.0)
        self.assertEqual([q["id"] for q in limits["quotas"][:3]], ["claude:five_hour", "claude:seven_day", "claude:extra_usage"])
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 98.0)
        self.assertEqual(limits["quotas"][1]["remainingPercent"], 83.0)
        self.assertEqual(limits["quotas"][2]["remaining"], 3750.0)
        self.assertEqual(limits["quotas"][2]["remainingPercent"], 75.0)
        self.assertEqual(limits["quotas"][4]["label"], "Claude 모델 7일")
        self.assertIsNone(limits["quotas"][4]["model"])
        self.assertNotIn("omelette", limits["quotas"][4]["id"])
        self.assertNotIn("omelette", limits["quotas"][4]["label"])

    def test_claude_usage_api_drops_codenamed_placeholder_rows(self) -> None:
        """Unreleased features arrive as codenames with no window and no reset.

        The live endpoint sends ~14 usage keys, most of them placeholders for
        features this account cannot use: `nimbus_quill`, `amber_ladder`,
        `iguana_necktie`, all `utilization: 0.0` with `resets_at: null`. Those
        were rendered as a generic "Claude 한도" row reading 100% remaining,
        sitting directly beside a real seven-day limit at 2% remaining — the
        opposite reading, from the same card.
        """
        limits = agentcat.claude_limits_from_usage_response(
            {
                "five_hour": {"utilization": 5.0, "resets_at": "2026-08-19T09:09:59Z"},
                "seven_day": {"utilization": 98.0, "resets_at": "2026-08-21T06:59:59Z"},
                "nimbus_quill": {"utilization": 0.0, "resets_at": None},
                "amber_ladder": {"utilization": 0.0, "resets_at": None},
                "tangelo": {"utilization": 0.0, "resets_at": None},
            }
        )

        ids = [q["id"] for q in limits["quotas"]]
        self.assertEqual(ids, ["claude:five_hour", "claude:seven_day"])
        self.assertEqual(limits["weeklyUsedPercent"], 98.0)
        # The real remaining figure must be the only one on offer.
        self.assertEqual([q["remainingPercent"] for q in limits["quotas"]], [95.0, 2.0])

    def test_claude_usage_api_keeps_unknown_keys_that_carry_a_reset(self) -> None:
        """A new limit is not a placeholder — shape decides, not a name list.

        Anthropic keeps adding scopes, so gating on a known-name allowlist would
        silently hide real limits until the client shipped an update. A reset
        time (or a placeable window) is what makes a row actionable.
        """
        limits = agentcat.claude_limits_from_usage_response(
            {
                "seven_day": {"utilization": 40.0, "resets_at": "2026-08-21T06:59:59Z"},
                "brand_new_limit": {"utilization": 12.0, "resets_at": "2026-08-22T06:59:59Z"},
            }
        )

        ids = [q["id"] for q in limits["quotas"]]
        self.assertEqual(len(ids), 2)
        self.assertTrue(any(i.startswith("claude:quota:") for i in ids))

    def test_claude_usage_api_payload_keeps_dynamic_scoped_capacity(self) -> None:
        limits = agentcat.claude_limits_from_usage_response(
            {
                "five_hour": {"utilization": 7.0, "resets_at": "2026-07-15T15:10:00Z"},
                "seven_day": {"utilization": 61.0, "resets_at": "2026-07-17T07:00:00Z"},
                "limits": [
                    {
                        "kind": "weekly_scoped",
                        "group": "weekly",
                        "percent": 100,
                        "resets_at": "2026-07-17T07:00:00Z",
                        "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
                    }
                ],
            }
        )

        scoped = [q for q in limits["quotas"] if q["id"].startswith("claude:scoped:")]
        self.assertEqual(len(scoped), 1)
        self.assertEqual(scoped[0]["label"], "Fable 7일")
        self.assertEqual(scoped[0]["model"], "Fable")
        self.assertEqual(scoped[0]["window"], "7d")
        self.assertEqual(scoped[0]["usedPercent"], 100.0)
        self.assertEqual(scoped[0]["remainingPercent"], 0.0)

    def test_claude_cached_limits_sanitizes_unknown_internal_quota_names(self) -> None:
        limits = agentcat.empty_limits(status="auto")
        limits["quotas"] = [
            {
                "id": "claude:seven_day_omelette",
                "label": "seven day omelette",
                "model": "unknown",
                "remainingPercent": 43.0,
                "usedPercent": 57.0,
            }
        ]

        sanitized = agentcat.sanitize_claude_cached_limits(limits)

        self.assertEqual(sanitized["quotas"][0]["label"], "Claude 모델 7일")
        self.assertIsNone(sanitized["quotas"][0]["model"])
        self.assertNotIn("omelette", sanitized["quotas"][0]["id"])

    def _write_claude_credentials(self, oauth: dict) -> None:
        creds_dir = agentcat.HOME / ".claude"
        creds_dir.mkdir(parents=True, exist_ok=True)
        (creds_dir / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": oauth}), encoding="utf-8"
        )

    def test_merge_limits_preserves_detection_reason(self) -> None:
        # build_snapshot merges configured (manual limits.json, usually empty) with the
        # runtime/live result. A not_configured live result must keep its reason so the
        # app can explain the failure instead of showing a blank "not configured".
        configured = agentcat.empty_limits()
        detected = agentcat.empty_limits(reason="token_missing")
        merged = agentcat.merge_limits(configured, detected)
        self.assertEqual(merged["status"], "not_configured")
        self.assertEqual(merged["reason"], "token_missing")

    def test_merge_limits_configured_ok_clears_stale_reason(self) -> None:
        configured = agentcat.normalize_limits({"week": 1000})  # status ok
        detected = agentcat.empty_limits(reason="not_applicable")
        merged = agentcat.merge_limits(configured, detected)
        self.assertEqual(merged["status"], "ok")
        self.assertIsNone(merged.get("reason"))

    def test_claude_oauth_credentials_reports_token_missing(self) -> None:
        with patch.object(agentcat.sys, "platform", "linux"):
            result = agentcat.read_claude_oauth_credentials()
        self.assertIsNone(result["oauth"])
        self.assertEqual(result["reason"], "token_missing")

    def test_claude_oauth_credentials_reads_file_credentials(self) -> None:
        self._write_claude_credentials({"accessToken": "tok", "expiresAt": 999})
        with patch.object(agentcat.sys, "platform", "linux"):
            result = agentcat.read_claude_oauth_credentials()
        self.assertIsNone(result["reason"])
        self.assertEqual(result["oauth"]["accessToken"], "tok")

    def test_claude_oauth_credentials_flags_keychain_denial(self) -> None:
        denied = agentcat.subprocess.CalledProcessError(45, "security")
        with patch.object(agentcat.sys, "platform", "darwin"), patch.object(
            agentcat.subprocess, "check_output", side_effect=denied
        ):
            result = agentcat.read_claude_oauth_credentials()
        self.assertIsNone(result["oauth"])
        self.assertEqual(result["reason"], "keychain_denied")

    def test_claude_oauth_credentials_keychain_not_found_is_token_missing(self) -> None:
        not_found = agentcat.subprocess.CalledProcessError(44, "security")
        with patch.object(agentcat.sys, "platform", "darwin"), patch.object(
            agentcat.subprocess, "check_output", side_effect=not_found
        ):
            result = agentcat.read_claude_oauth_credentials()
        self.assertEqual(result["reason"], "token_missing")

    def test_claude_oauth_credentials_honors_claude_config_dir(self) -> None:
        alt = self.root / "alt-claude"
        alt.mkdir()
        (alt / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "alt-tok"}}), encoding="utf-8"
        )
        with patch.object(agentcat.sys, "platform", "linux"), patch.dict(
            agentcat.os.environ, {"CLAUDE_CONFIG_DIR": str(alt)}
        ):
            result = agentcat.read_claude_oauth_credentials()
        self.assertIsNone(result["reason"])
        self.assertEqual(result["oauth"]["accessToken"], "alt-tok")

    def test_claude_usage_response_without_quotas_is_cacheable_not_applicable(self) -> None:
        limits = agentcat.claude_limits_from_usage_response({})
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "not_applicable")
        # The definitive negative is now cached, so the 60s tick stops re-probing.
        agentcat.write_live_limits_cache("claude", limits)
        cached = agentcat.cached_live_limits("claude", agentcat.LIVE_LIMITS_MAX_AGE_SECONDS)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["reason"], "not_applicable")

    def test_doctor_report_flags_missing_providers(self) -> None:
        with patch.object(agentcat.sys, "platform", "linux"), patch.object(
            agentcat.urllib.request, "urlopen", side_effect=OSError("no daemon")
        ):
            report = agentcat.doctor_report()
        by_id = {check["id"]: check for check in report["checks"]}
        self.assertEqual(by_id["daemon.reachable"]["status"], "error")
        self.assertEqual(by_id["daemon.reachable"]["reason"], "daemon_unreachable")
        self.assertEqual(by_id["claude.credentials"]["reason"], "token_missing")
        self.assertEqual(by_id["claude.journal"]["reason"], "journal_dir_not_found")
        self.assertEqual(report["status"], "broken")

    def test_doctor_report_ok_when_claude_data_present(self) -> None:
        proj = agentcat.CLAUDE_PROJECTS_DIR / "acme"
        proj.mkdir(parents=True)
        (proj / "session.jsonl").write_text("{}\n", encoding="utf-8")
        self._write_claude_credentials({"accessToken": "tok"})
        with patch.object(agentcat.sys, "platform", "linux"), patch.object(
            agentcat.urllib.request, "urlopen", side_effect=OSError("no daemon")
        ):
            report = agentcat.doctor_report()
        by_id = {check["id"]: check for check in report["checks"]}
        self.assertEqual(by_id["claude.credentials"]["status"], "ok")
        self.assertEqual(by_id["claude.journal"]["status"], "ok")

    def test_redact_paths_strips_username_and_repo_names(self) -> None:
        # A daemon log line with both the slash path and Claude Code's dash-encoded
        # project dir must lose the username AND the repo/project name.
        line = (
            "WARNING scan_claude_journal: cannot read "
            "/Users/alice/.claude/projects/-Users-alice-Work-secret-repo/9f2b.jsonl"
        )
        red = agentcat._redact_paths(line)
        self.assertNotIn("alice", red)
        self.assertNotIn("secret-repo", red)
        self.assertNotIn("/Users/", red)

    def test_doctor_daemon_reachable_rejects_foreign_200(self) -> None:
        class ForeignResp:
            status = 200

            def read(self, _n: int = -1) -> bytes:
                return b"<html>some other app</html>"

            def __enter__(self) -> "ForeignResp":
                return self

            def __exit__(self, *_a: object) -> bool:
                return False

        with patch.object(agentcat.sys, "platform", "linux"), patch.object(
            agentcat.urllib.request, "urlopen", return_value=ForeignResp()
        ):
            report = agentcat.doctor_report()
        by_id = {check["id"]: check for check in report["checks"]}
        self.assertEqual(by_id["daemon.reachable"]["status"], "error")

    def test_not_applicable_cache_uses_short_ttl(self) -> None:
        limits = agentcat.claude_limits_from_usage_response({})
        agentcat.write_live_limits_cache("claude", limits)
        self.assertIsNotNone(agentcat.cached_live_limits("claude", agentcat.LIVE_LIMITS_MAX_AGE_SECONDS))
        # Backdate past the short TTL: it must expire even though max_age is 900s.
        raw = json.loads(agentcat.LIVE_LIMITS_CACHE.read_text(encoding="utf-8"))
        raw["claude"]["cachedAt"] -= agentcat.LIVE_LIMITS_NOT_APPLICABLE_TTL + 5
        agentcat.LIVE_LIMITS_CACHE.write_text(json.dumps(raw), encoding="utf-8")
        self.assertIsNone(agentcat.cached_live_limits("claude", agentcat.LIVE_LIMITS_MAX_AGE_SECONDS))

    def test_doctor_bundle_is_privacy_safe(self) -> None:
        bundle = self.root / "support.md"
        report = {
            "connectorVersion": "26.27.3",
            "status": "ok",
            "checks": [{"id": "x", "status": "ok", "detail": str(agentcat.HOME / "secret" / "path")}],
        }
        agentcat.write_support_bundle(bundle, report)
        text = bundle.read_text(encoding="utf-8")
        self.assertNotIn(str(agentcat.HOME), text)
        self.assertIn("~/secret/path", text.replace("\\", "/"))

    def test_fetch_llm_usage_fresh_returns_ondemand_contract(self) -> None:
        with patch.object(agentcat.sys, "platform", "linux"):
            payload = agentcat.fetch_llm_usage_fresh()
        self.assertIn("generatedAt", payload)
        self.assertEqual(set(payload["providers"]), {"claude", "codex", "gemini", "antigravity", "grok", "kimi"})
        # Antigravity rides the same on-demand path as the other OAuth providers
        # (26.28.1) so the Live panel's manual refresh agrees with /v1/snapshot.
        antigravity = payload["providers"]["antigravity"]
        self.assertIsNone(antigravity["cost_usd"])
        claude = payload["providers"]["claude"]
        self.assertEqual(claude["reason"], "token_missing")
        self.assertIsNone(claude["cost_usd"])
        self.assertEqual(
            claude["tokens"], {"total": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        )

    def test_claude_live_limits_force_bypasses_cache(self) -> None:
        cached = agentcat.empty_limits(status="auto")
        cached["quotas"] = [{"id": "x", "label": "7d", "usedPercent": 10.0, "remainingPercent": 90.0}]
        agentcat.write_live_limits_cache("claude", cached)
        # Without force: the fresh cache is returned (no creds read, no network).
        self.assertEqual(agentcat.claude_live_limits().get("status"), "auto")
        # With force: cache is skipped → falls through to the (missing) token reason.
        with patch.object(agentcat.sys, "platform", "linux"):
            forced = agentcat.claude_live_limits(force=True)
        self.assertEqual(forced.get("reason"), "token_missing")

    def test_live_usage_provider_picks_tightest_quota(self) -> None:
        limits = agentcat.empty_limits(status="auto")
        limits["quotas"] = [
            {"id": "a", "label": "5h", "usedPercent": 20.0, "remainingPercent": 80.0, "resetAt": 111},
            {"id": "b", "label": "7d", "usedPercent": 75.0, "remainingPercent": 25.0, "resetAt": 222},
        ]
        provider = agentcat.live_usage_provider_from_limits(limits)
        self.assertEqual(provider["status"], "ok")
        self.assertEqual(provider["quota"]["remaining_percent"], 25.0)
        self.assertEqual(provider["quota"]["reset_description"], "7d")
        self.assertIsNone(provider["cost_usd"])

    def test_claude_live_limits_reports_reason_when_no_token(self) -> None:
        with patch.object(agentcat.sys, "platform", "linux"):
            limits = agentcat.claude_live_limits()
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "token_missing")

    def test_claude_live_limits_reports_expired_token_without_network(self) -> None:
        self._write_claude_credentials({"accessToken": "tok", "expiresAt": 1})

        def no_network(*_args, **_kwargs):
            raise AssertionError("must not call the usage API for an expired token")

        with patch.object(agentcat.sys, "platform", "linux"), patch.object(
            agentcat.urllib.request, "urlopen", side_effect=no_network
        ):
            limits = agentcat.claude_live_limits()
        # Claude Code's own login is never refreshed by the connector (R1).
        self.assertEqual(limits["status"], "not_configured")
        self.assertEqual(limits["reason"], "cli_login_expired")

    def test_gemini_quota_api_payload_builds_model_remaining(self) -> None:
        limits = agentcat.gemini_limits_from_quota_response(
            {
                "buckets": [
                    {
                        "modelId": "gemini-2.5-flash",
                        "remainingFraction": 0.984,
                        "resetTime": "2026-05-07T02:57:47Z",
                        "tokenType": "REQUESTS",
                    },
                    {
                        "modelId": "gemini-2.5-pro",
                        "remainingFraction": 1,
                        "resetTime": "2026-05-07T11:19:25Z",
                        "tokenType": "REQUESTS",
                    },
                ]
            },
            {"paidTier": {"id": "g1-pro-tier", "name": "Gemini Code Assist in Google One AI Pro"}},
        )

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["planType"], "Gemini Code Assist in Google One AI Pro")
        self.assertEqual(limits["quotas"][0]["label"], "Gemini Pro")
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 100.0)
        self.assertAlmostEqual(limits["quotas"][1]["usedPercent"], 1.6)

    def test_gemini_quota_prioritizes_constrained_models_for_compact_ui(self) -> None:
        limits = agentcat.gemini_limits_from_quota_response(
            {
                "buckets": [
                    {
                        "modelId": "gemini-3-pro-preview",
                        "remainingFraction": 1,
                        "resetTime": "2026-05-07T11:19:25Z",
                        "tokenType": "REQUESTS",
                    },
                    {
                        "modelId": "gemini-3.1-pro-preview",
                        "remainingFraction": 1,
                        "resetTime": "2026-05-07T11:19:25Z",
                        "tokenType": "REQUESTS",
                    },
                    {
                        "modelId": "gemini-3-flash-preview",
                        "remainingFraction": 0.953,
                        "resetTime": "2026-05-07T06:00:00Z",
                        "tokenType": "REQUESTS",
                    },
                    {
                        "modelId": "gemini-3.1-flash-lite",
                        "remainingFraction": 0.9925,
                        "resetTime": "2026-05-07T05:00:00Z",
                        "tokenType": "REQUESTS",
                    },
                ]
            },
            {"paidTier": {"name": "Gemini Code Assist in Google One AI Pro"}},
        )

        self.assertEqual(limits["quotas"][0]["model"], "gemini-3-flash-preview")
        self.assertAlmostEqual(limits["quotas"][0]["usedPercent"], 4.7)
        self.assertEqual(limits["quotas"][1]["model"], "gemini-3.1-flash-lite")

    def test_gemini_cached_limits_are_reprioritized_for_compact_ui(self) -> None:
        cached = agentcat.empty_limits(status="auto")
        cached["quotas"] = [
            {"id": "gemini:pro", "label": "Gemini Pro", "model": "gemini-3-pro-preview", "remainingPercent": 100},
            {"id": "gemini:pro2", "label": "Gemini 3.1 Pro", "model": "gemini-3.1-pro-preview", "remainingPercent": 100},
            {"id": "gemini:flash", "label": "Gemini 3 Flash", "model": "gemini-3-flash-preview", "remainingPercent": 95.3},
            {"id": "gemini:lite", "label": "Gemini 3.1 Flash Lite", "model": "gemini-3.1-flash-lite", "remainingPercent": 99.25},
        ]

        normalized = agentcat.normalize_gemini_limits(cached)

        self.assertEqual(normalized["quotas"][0]["model"], "gemini-3-flash-preview")
        self.assertEqual(normalized["quotas"][1]["model"], "gemini-3.1-flash-lite")

    def test_gemini_local_project_id_prefers_env(self) -> None:
        with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "env-proj-1"}, clear=False):
            self.assertEqual(agentcat.gemini_local_project_id(), "env-proj-1")

    def test_gemini_local_project_id_reads_antigravity_cache_file(self) -> None:
        path = agentcat.antigravity_local_project_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("agyproj123456789", encoding="utf-8")
        env = {key: "" for key in ("GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID")}
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(agentcat.gemini_local_project_id(path), "agyproj123456789")

    def test_gemini_live_limits_fetches_quota_without_project(self) -> None:
        # Consumer Code Assist no longer returns cloudaicompanionProject.
        # retrieveUserQuota({}) still has remainingFraction + resetTime.
        quota = {
            "buckets": [
                {
                    "modelId": "gemini-2.5-pro",
                    "remainingFraction": 0.4,
                    "resetTime": "2026-08-20T09:36:27Z",
                    "tokenType": "REQUESTS",
                }
            ]
        }
        calls: list = []

        def fake_post(method, payload, token):
            calls.append((method, payload))
            if method == "loadCodeAssist":
                return {"allowedTiers": [{"id": "standard-tier"}]}
            if method == "retrieveUserQuota":
                self.assertEqual(payload, {})
                return quota
            raise AssertionError(method)

        with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "", "GOOGLE_CLOUD_PROJECT_ID": ""}, clear=False), \
             patch.object(agentcat, "read_gemini_auth_type", return_value="oauth-personal"), \
             patch.object(agentcat, "gemini_access_token", return_value="tok"), \
             patch.object(agentcat, "gemini_code_assist_post", side_effect=fake_post):
            limits = agentcat.gemini_live_limits(force=True)

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 40.0)
        self.assertEqual(limits["quotas"][0]["usedPercent"], 60.0)
        self.assertEqual(limits["quotas"][0]["resetAt"], agentcat.reset_epoch("2026-08-20T09:36:27Z"))
        self.assertEqual([method for method, _ in calls], ["loadCodeAssist", "retrieveUserQuota"])

    def test_unwrap_antigravity_oauth_token_flattens_nested_token(self) -> None:
        flat = agentcat.unwrap_antigravity_oauth_token(
            {"token": {"access_token": "x", "refresh_token": "y"}, "auth_method": "oauth"}
        )

        self.assertEqual(flat["access_token"], "x")
        self.assertEqual(flat["refresh_token"], "y")
        self.assertEqual(flat["auth_method"], "oauth")
        self.assertNotIn("token", flat)

    def test_unwrap_antigravity_oauth_token_passes_through_flat_payload(self) -> None:
        raw = {"access_token": "x", "refresh_token": "y"}

        self.assertEqual(agentcat.unwrap_antigravity_oauth_token(raw), raw)

    def test_gemini_ignores_antigravity_token_which_antigravity_reads(self) -> None:
        # Since 26.28.0 Antigravity is probed independently. The gemini cred reader must
        # NOT pick up Antigravity's token (audit M3 — double-count + wrong-client refresh);
        # read_antigravity_oauth_credentials is the one that reads + unwraps it.
        token_path = agentcat.HOME / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        token_path.parent.mkdir(parents=True)
        token_path.write_text(
            json.dumps(
                {
                    "token": {
                        "access_token": "x",
                        "token_type": "Bearer",
                        "refresh_token": "y",
                        "expiry": "2026-06-12T00:00:00Z",
                    },
                    "auth_method": "oauth",
                }
            ),
            encoding="utf-8",
        )

        self.assertIsNone(agentcat.read_gemini_oauth_credentials())

        creds = agentcat.read_antigravity_oauth_credentials()
        self.assertIsNotNone(creds)
        self.assertEqual(creds["access_token"], "x")
        self.assertEqual(creds["refresh_token"], "y")
        self.assertEqual(creds["expiry"], "2026-06-12T00:00:00Z")
        self.assertNotIn("token", creds)

    def test_gemini_oauth_credentials_reads_only_gemini_creds(self) -> None:
        # M3: gemini reads ONLY ~/.gemini/oauth_creds.json. Antigravity sibling paths
        # are no longer probed here (Antigravity has its own reader).
        gemini_creds = agentcat.HOME / ".gemini" / "oauth_creds.json"
        antigravity_dir = agentcat.HOME / ".gemini" / "antigravity-cli"
        antigravity_dir.mkdir(parents=True)
        (antigravity_dir / "oauth_creds.json").write_text(json.dumps({"access_token": "antigravity"}), encoding="utf-8")
        (antigravity_dir / "antigravity-oauth-token").write_text(
            json.dumps({"token": {"access_token": "wrapped"}}), encoding="utf-8"
        )

        # Only Antigravity creds present → gemini reader returns None.
        self.assertIsNone(agentcat.read_gemini_oauth_credentials())

        # Gemini's own creds are read when present.
        gemini_creds.write_text(json.dumps({"access_token": "gemini"}), encoding="utf-8")
        self.assertEqual(agentcat.read_gemini_oauth_credentials()["access_token"], "gemini")

    def test_gemini_auth_type_reads_antigravity_settings_legacy_key(self) -> None:
        settings_path = agentcat.HOME / ".gemini" / "antigravity-cli" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        settings_path.write_text(json.dumps({"selectedAuthType": "oauth-personal"}), encoding="utf-8")

        self.assertEqual(agentcat.read_gemini_auth_type(), "oauth-personal")

    def test_gemini_auth_type_falls_back_to_oauth_personal_when_creds_exist(self) -> None:
        # The settings-less fallback fires on gemini's OWN creds (M3: no longer on the
        # Antigravity token, which has its own probe).
        (agentcat.HOME / ".gemini").mkdir(parents=True)
        (agentcat.HOME / ".gemini" / "oauth_creds.json").write_text(
            json.dumps({"access_token": "x", "refresh_token": "y"}), encoding="utf-8"
        )

        env = {"GOOGLE_GENAI_USE_GCA": "", "GEMINI_API_KEY": "", "GOOGLE_GENAI_USE_VERTEXAI": ""}
        with patch.dict(agentcat.os.environ, env):
            self.assertEqual(agentcat.read_gemini_auth_type(), "oauth-personal")

    def test_live_limit_cache_returns_stale_limits_when_allowed(self) -> None:
        limits = agentcat.empty_limits(status="auto")
        limits["quotas"] = [
            {
                "id": "claude:seven_day",
                "label": "7일",
                "remainingPercent": 83.0,
                "usedPercent": 17.0,
            }
        ]
        agentcat.write_live_limits_cache("claude", limits)

        fresh = agentcat.cached_live_limits("claude", 300)
        stale = agentcat.cached_live_limits("claude", -1, allow_stale=True)

        self.assertIsNotNone(fresh)
        self.assertEqual(fresh["quotas"][0]["remainingPercent"], 83.0)
        self.assertTrue(stale["stale"])

    def test_live_limit_cache_keeps_error_for_backoff(self) -> None:
        limits = agentcat.live_limit_error(RuntimeError("HTTP Error 429: Too Many Requests"), "usage-api")
        agentcat.write_live_limits_cache("codex", limits)

        cached = agentcat.cached_live_limits("codex", -1)

        self.assertIsNotNone(cached)
        self.assertEqual(cached["status"], "error")
        self.assertIn("Too Many Requests", cached["error"])
        self.assertFalse(cached.get("stale", False))

    def test_snapshot_exposes_connector_metadata_and_capabilities(self) -> None:
        snapshot = agentcat.build_snapshot()

        self.assertEqual(snapshot["schemaVersion"], 4)
        self.assertEqual(snapshot["contractVersion"], 1)
        self.assertEqual(snapshot["connectorVersion"], agentcat.CONNECTOR_VERSION)
        self.assertIn("update", snapshot)
        self.assertIn("daemon", snapshot)
        self.assertIn("activity.memory", snapshot["capabilities"])
        self.assertIn("connector.contract.v1", snapshot["capabilities"])
        self.assertIn("connector.daemon.status.v1", snapshot["capabilities"])
        self.assertIn("connector.autoUpdate", snapshot["capabilities"])
        self.assertIn("connector.channel", snapshot["capabilities"])
        self.assertIn("limits.quotaFallbackOn429", snapshot["capabilities"])
        self.assertIn("limits.claude.statuslineQuotas", snapshot["capabilities"])
        self.assertIn("usage.hourlyTokens", snapshot["capabilities"])
        self.assertEqual(snapshot["update"]["channel"]["channel"], "public")

    def test_snapshot_discards_update_results_from_previous_runtime(self) -> None:
        for latest in ("26.37.0", "26.41.4", "26.42.0"):
            for enabled in (True, False):
                with self.subTest(latest=latest, enabled=enabled):
                    state = {
                        "currentVersion": "26.32.4",
                        "checkedAt": "2026-08-17T00:00:00Z",
                        "latestVersion": latest,
                        "remoteVersion": latest,
                        "updateAvailable": True,
                        "status": "update_available",
                        "enabled": True,
                        "reason": "enabled",
                        "rollout": {"bucketAllowed": True},
                        "installPid": 12345,
                        "message": "updating an older runtime",
                        "error": "old error",
                    }
                    agentcat.write_auto_update_state(state)
                    with patch.object(agentcat, "CONNECTOR_VERSION", "26.41.4"), \
                            patch.object(agentcat, "auto_update_enabled_status", return_value=(enabled, "test")), \
                            patch.object(agentcat, "check_auto_update_once") as check, \
                            patch.object(agentcat.urllib.request, "urlopen", side_effect=AssertionError("network forbidden")):
                        snapshot = agentcat.build_snapshot()
                        agentcat.write_json_atomic(agentcat.LATEST_SNAPSHOT, snapshot)
                        served = json.loads(b"".join(agentcat.snapshot_for_http()))
                    check.assert_not_called()
                    for payload in (snapshot, served):
                        update = payload["update"]
                        self.assertEqual(update["currentVersion"], payload["connectorVersion"])
                        self.assertEqual(update["currentVersion"], "26.41.4")
                        self.assertEqual(update["channel"]["currentVersion"], "26.41.4")
                        self.assertEqual(update["status"], "idle" if enabled else "disabled")
                        self.assertEqual(update["enabled"], enabled)
                        for key in ("checkedAt", "latestVersion", "remoteVersion", "updateAvailable",
                                    "installPid", "message", "error"):
                            self.assertNotIn(key, update)
                        self.assertEqual(update["rollout"]["reason"], "not_checked")
                    self.assertEqual(agentcat.read_auto_update_state(), state)

    def test_auto_update_snapshot_preserves_fresh_check_results(self) -> None:
        state = {
            "currentVersion": agentcat.CONNECTOR_VERSION,
            "checkedAt": agentcat.now_iso(),
            "latestVersion": "99.0.0",
            "remoteVersion": "99.0.0",
            "updateAvailable": True,
            "status": "update_available",
            "enabled": True,
            "reason": "enabled",
            "rollout": {"percent": 100, "bucketAllowed": True},
        }
        agentcat.write_auto_update_state(state)
        with patch.object(agentcat.urllib.request, "urlopen", side_effect=AssertionError("network forbidden")):
            snapshot = agentcat.auto_update_status_snapshot()
        for key, value in state.items():
            self.assertEqual(snapshot[key], value)
        self.assertEqual(agentcat.read_auto_update_state(), state)

    def test_connector_version_parser_and_comparison(self) -> None:
        text = 'CONNECTOR_VERSION = os.environ.get("AGENTCAT_CONNECTOR_VERSION", "26.22.10")'

        self.assertEqual(agentcat.parse_connector_version_from_text(text), "26.22.10")
        self.assertTrue(agentcat.is_newer_connector_version("26.22.10", "26.22.9"))
        self.assertFalse(agentcat.is_newer_connector_version("26.22.9", "26.22.10"))

    def test_auto_update_check_starts_installer_for_new_managed_version(self) -> None:
        install_dir = (agentcat.AGENTCAT_HOME / "connectors").resolve()
        install_dir.mkdir(parents=True)
        (install_dir / ("install.ps1" if agentcat.IS_WINDOWS else "install.sh")).write_text("trusted", encoding="utf-8")
        proc = type("Proc", (), {"pid": 12345})()

        with patch.dict(agentcat.os.environ, {
            "AGENTCAT_AUTO_UPDATE": "1",
            "AGENTCAT_CONNECTOR_VERSION": "",
            "AGENTCAT_CONNECTORS_DIR": str(install_dir),
        }), \
                patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir), \
                patch.object(agentcat, "fetch_remote_connector_version", return_value="99.0.0"), \
                patch.object(agentcat, "connector_rollout_status", return_value={"bucketAllowed": True}), \
                patch.object(agentcat, "start_auto_update_install", return_value=proc) as starter:
            state = agentcat.check_auto_update_once(apply_update=True)

        self.assertEqual(state["status"], "update_started")
        self.assertEqual(state["remoteVersion"], "99.0.0")
        self.assertEqual(state["installPid"], 12345)
        starter.assert_called_once_with("99.0.0")

    def test_auto_update_check_does_not_update_from_dev_checkout(self) -> None:
        with patch.dict(agentcat.os.environ, {
            "AGENTCAT_AUTO_UPDATE": "1",
            "AGENTCAT_CONNECTOR_VERSION": "",
            "AGENTCAT_CONNECTORS_DIR": str(agentcat.AGENTCAT_HOME / "connectors"),
        }), \
                patch.object(agentcat, "current_connector_repo_dir", return_value=self.root / "dev"):
            state = agentcat.check_auto_update_once(apply_update=True)

        self.assertEqual(state["status"], "disabled")
        self.assertIn("outside the managed install", state["reason"])

    def test_http_snapshot_preserves_cached_provider_generated_at(self) -> None:
        agentcat.LATEST_SNAPSHOT.write_text(
            json.dumps(
                {
                    "schemaVersion": 4,
                    "generatedAt": "2026-05-01T00:00:00Z",
                    "providers": {"claude": {"status": "ok"}},
                    "activity": {"status": "old"},
                }
            ),
            encoding="utf-8",
        )

        with patch.object(agentcat, "refresh_activity_if_stale"):
            agentcat.initialize_http_snapshot_cache()
            snapshot = json.loads(b"".join(agentcat.snapshot_for_http()))

        self.assertEqual(snapshot["generatedAt"], "2026-05-01T00:00:00Z")
        self.assertIn("servedAt", snapshot)
        self.assertEqual(snapshot["activity"], {"status": "old"})

    def test_version_json_matches_snapshot_schema_version(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(agentcat.command_version(agentcat.argparse.Namespace(json=True)), 0)
        payload = json.loads(buf.getvalue())

        self.assertEqual(payload["connectorVersion"], agentcat.CONNECTOR_VERSION)
        self.assertEqual(payload["schemaVersion"], agentcat.SCHEMA_VERSION)
        self.assertEqual(payload["schemaVersion"], 4)

    def test_http_version_endpoint_does_not_build_snapshot(self) -> None:
        server = agentcat.ThreadingHTTPServer(("127.0.0.1", 0), agentcat.AgentCatHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with patch.object(agentcat, "snapshot_for_http", side_effect=AssertionError("snapshot called")):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/version", timeout=2.0) as response:
                    payload = json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            thread.join(timeout=2.0)
            server.server_close()

        self.assertEqual(payload, agentcat.connector_version_payload())

    def test_codex_runtime_limits_reads_latest_token_count_event(self) -> None:
        session_dir = agentcat.HOME / ".codex" / "sessions" / "2026" / "05" / "06"
        session_dir.mkdir(parents=True)
        rollout = session_dir / "rollout-test.jsonl"
        rollout.write_text(
            json.dumps(
                {
                    "payload": {
                        "type": "token_count",
                        "info": {"model_context_window": 258400},
                        "rate_limits": {
                            "plan_type": "pro",
                            "primary": {
                                "used_percent": 8,
                                "window_minutes": 300,
                                "resets_at": 1770000100,
                            },
                            "secondary": {
                                "used_percent": 13,
                                "resets_at": 1770000200,
                            },
                        },
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )

        limits = agentcat.codex_runtime_limits()

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["sessionTokens"], 258400)
        self.assertEqual(limits["shortUsedPercent"], 8.0)
        self.assertEqual(limits["shortWindowMinutes"], 300)
        self.assertEqual(limits["weeklyUsedPercent"], 13.0)
        self.assertEqual(limits["weeklyResetAt"], 1770000200)
        self.assertEqual(limits["planType"], "pro")

    def test_codex_runtime_limits_reads_a_weekly_window_sent_as_primary(self) -> None:
        """Codex now sends one weekly window in `primary`, with `secondary` null.

        Keying off the slot name filed that 97% as a *short* window and left the
        weekly percent empty, so whenever the live usage API was unavailable the
        menu bar had no weekly number to show at all.
        """
        session_dir = agentcat.HOME / ".codex" / "sessions" / "2026" / "08" / "18"
        session_dir.mkdir(parents=True)
        (session_dir / "rollout-weekly-primary.jsonl").write_text(
            json.dumps(
                {
                    "payload": {
                        "type": "token_count",
                        "info": {"model_context_window": 258400},
                        "rate_limits": {
                            "plan_type": "pro",
                            "primary": {
                                "used_percent": 97,
                                "window_minutes": 10080,
                                "resets_at": 1787196544,
                            },
                            "secondary": None,
                        },
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )

        limits = agentcat.codex_runtime_limits()

        self.assertEqual(limits["weeklyUsedPercent"], 97.0)
        self.assertEqual(limits["weeklyResetAt"], 1787196544)
        self.assertIsNone(limits["shortUsedPercent"])

    def test_codex_snapshot_counts_today_week_month_and_all_tokens(self) -> None:
        codex_dir = agentcat.HOME / ".codex"
        codex_dir.mkdir(parents=True)
        db_path = codex_dir / "state_test.sqlite"
        now = dt.datetime.now(dt.timezone.utc)
        rows = [
            (10, "gpt-test", now.isoformat()),
            (20, "gpt-test", (now - dt.timedelta(days=3)).isoformat()),
            (30, "gpt-test", (now - dt.timedelta(days=20)).isoformat()),
            (40, "gpt-test", (now - dt.timedelta(days=45)).isoformat()),
        ]
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("create table threads(tokens_used integer, model text, updated_at text)")
            conn.executemany("insert into threads(tokens_used, model, updated_at) values (?, ?, ?)", rows)
            conn.commit()

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["today"], 10)
        self.assertEqual(snapshot["tokens"]["week"], 30)
        self.assertEqual(snapshot["tokens"]["month"], 60)
        self.assertEqual(snapshot["tokens"]["all"], 100)

        # PR-A: hourly buckets emitted next to dailyTokens. Sum of all
        # buckets must match the all-time total.
        hourly = snapshot.get("hourlyTokens", {})
        self.assertIsInstance(hourly, dict)
        self.assertGreater(len(hourly), 0)
        self.assertEqual(sum(hourly.values()), 100)
        # Keys are sortable YYYY-MM-DDTHH strings.
        for key in hourly:
            self.assertRegex(key, r"^\d{4}-\d{2}-\d{2}T\d{2}$")

    def test_codex_snapshot_infers_missing_model_from_rollout_metadata(self) -> None:
        codex_dir = agentcat.HOME / ".codex"
        codex_dir.mkdir(parents=True)
        sessions_dir = codex_dir / "sessions" / "2026" / "05" / "15"
        sessions_dir.mkdir(parents=True)
        rollout_path = sessions_dir / "rollout-test.jsonl"
        rollout_path.write_text(
            json.dumps({"type": "session_meta", "payload": {"model_provider": "openai"}}) + "\n"
            + json.dumps(
                {
                    "type": "turn_context",
                    "payload": {
                        "model": "gpt-5.4",
                        "collaboration_mode": {"settings": {"model": "gpt-5.4"}},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        db_path = codex_dir / "state_test.sqlite"
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "create table threads(tokens_used integer, model text, updated_at integer, rollout_path text)"
            )
            conn.execute(
                "insert into threads(tokens_used, model, updated_at, rollout_path) values (?, ?, ?, ?)",
                (42, None, now, str(rollout_path)),
            )
            conn.commit()

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["models"]["gpt-5.4"]["all"], 42)
        self.assertNotIn("unknown", snapshot["models"])

    # --- Codex sessions-JSONL per-class reader -------------------------------

    def _write_codex_session(self, name: str, lines: list, *, archived: bool = False) -> Path:
        root_name = "archived_sessions" if archived else "sessions"
        sessions_dir = agentcat.HOME / ".codex" / root_name / "2026" / "06" / "18"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        path = sessions_dir / name
        path.write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
        )
        return path

    @staticmethod
    def _token_count_event(usage: dict, ts: str, cwd=None, *, total_usage=None) -> dict:
        info = {}
        if usage is not None:
            info["last_token_usage"] = usage
        if total_usage is not None:
            info["total_token_usage"] = total_usage
        payload = {"type": "token_count", "info": info}
        if cwd is not None:
            payload["cwd"] = cwd
        return {"type": "event_msg", "payload": payload, "timestamp": ts}

    def _write_codex_state(
        self,
        tokens: int,
        updated_at,
        *,
        model: str = "gpt-old",
        cwd: str = "/Users/me/projects/state",
        sqlite_subdir: bool = False,
    ) -> Path:
        codex_dir = agentcat.HOME / ".codex"
        if sqlite_subdir:
            codex_dir = codex_dir / "sqlite"
        codex_dir.mkdir(parents=True, exist_ok=True)
        db_path = codex_dir / "state_5.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "create table threads(tokens_used integer, model text, updated_at, rollout_path text, cwd text)"
            )
            conn.execute(
                "insert into threads(tokens_used, model, updated_at, rollout_path, cwd) values (?, ?, ?, ?, ?)",
                (tokens, model, updated_at, None, cwd),
            )
            conn.commit()
        return db_path

    def test_codex_sessions_jsonl_sums_per_class_and_attributes_model(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-a.jsonl",
            [
                {"type": "session_meta", "payload": {"model_provider": "openai"}},
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                # input 100 (30 cached -> cacheRead, 70 uncached input),
                # output 40, of which 10 are reasoning -> 40 output
                self._token_count_event(
                    {
                        "input_tokens": 100,
                        "cached_input_tokens": 30,
                        "output_tokens": 40,
                        "reasoning_output_tokens": 10,
                    },
                    now,
                    cwd="/Users/me/projects/alpha",
                ),
                # second turn, same model: input 50 (0 cached), output 20
                self._token_count_event(
                    {
                        "input_tokens": 50,
                        "cached_input_tokens": 0,
                        "output_tokens": 20,
                        "reasoning_output_tokens": 0,
                    },
                    now,
                    cwd="/Users/me/projects/alpha",
                ),
            ],
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        source = str(snapshot["source"]).replace("\\", "/")
        self.assertTrue(source.endswith("sessions/**/*.jsonl"))
        # uncached input: (100-30) + 50 = 120
        self.assertEqual(snapshot["tokens"]["inputTokens"], 120)
        # output: 40 + 20 = 60. reasoning_output_tokens is a *breakdown* of
        # output_tokens, not a sibling — every real token_count event satisfies
        # total_tokens == input_tokens + output_tokens. Adding the 10 reasoning
        # tokens again would double-count them, which is what this file used to
        # assert.
        self.assertEqual(snapshot["tokens"]["outputTokens"], 60)
        # cacheRead == cached_input: 30 + 0 = 30
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 30)
        # all-time total == sum of classes == input_tokens + output_tokens,
        # matching the total_tokens Codex writes for the same turns.
        self.assertEqual(snapshot["tokens"]["all"], 120 + 60 + 30)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 120 + 60 + 30)
        # model attributed from the preceding turn_context
        model = snapshot["models"]["gpt-5.4"]
        self.assertEqual(model["inputTokens"], 120)
        self.assertEqual(model["outputTokens"], 60)
        self.assertEqual(model["cacheReadInputTokens"], 30)
        self.assertNotIn("unknown", snapshot["models"])
        # project attributed via cwd
        self.assertEqual(snapshot["projects"]["status"], "ok")
        project = snapshot["projects"]["items"][0]
        self.assertEqual(project["path"], "alpha")
        self.assertEqual(project["name"], "alpha")
        self.assertEqual(project["id"], agentcat.short_stable_hash("/Users/me/projects/alpha"))
        self.assertNotIn("/Users/", json.dumps(snapshot))
        # breakdown chat == token_count turns
        self.assertEqual(snapshot["breakdown"]["chat"], 2)
        # hourly buckets sum to all-time total
        self.assertEqual(sum(snapshot["hourlyTokens"].values()), 120 + 60 + 30)

    def test_codex_totals_match_the_total_tokens_codex_itself_reports(self) -> None:
        """The connector's `all` must equal Codex's own `total_tokens`.

        This is the invariant that caught a 2x over-count in the field: Codex
        writes total_tokens == input_tokens + output_tokens, with
        cached_input_tokens a slice of input and reasoning_output_tokens a slice
        of output. Summing the connector's three classes has to land on the same
        number, so any future "add another sub-field" change fails here rather
        than silently doubling a user's reported usage.
        """
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        usage = {
            "input_tokens": 1000,
            "cached_input_tokens": 950,
            "output_tokens": 80,
            "reasoning_output_tokens": 60,
            "total_tokens": 1080,
        }
        self._write_codex_session(
            "rollout-invariant.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(usage, now),
            ],
        )

        snapshot = agentcat.codex_snapshot()
        tokens = snapshot["tokens"]

        self.assertEqual(tokens["all"], usage["total_tokens"])
        self.assertEqual(
            tokens["inputTokens"] + tokens["cacheReadInputTokens"] + tokens["outputTokens"],
            usage["total_tokens"],
        )
        # cached is a slice of input, so uncached input is the remainder.
        self.assertEqual(tokens["cacheReadInputTokens"], 950)
        self.assertEqual(tokens["inputTokens"], 50)
        # reasoning is a slice of output, never added on top of it.
        self.assertEqual(tokens["outputTokens"], 80)

    def test_stale_cursor_version_discards_persisted_rollups(self) -> None:
        """A cursor from an older version must not survive a counting fix.

        The cursor keeps accumulated totals *and* a per-file byte offset, so a
        file already read to EOF is never re-parsed. When the hardlink dedup
        shipped without bumping the version, affected users kept serving a
        permanently doubled total from cursor state that no code path could
        correct. Bumping the version is the only thing that rebuilds it.
        """
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        path = self._write_codex_session(
            "rollout-stale.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5},
                    now,
                ),
            ],
        )
        # A previous-version cursor claiming the file is fully consumed, with an
        # inflated rollup attached.
        agentcat.CODEX_SESSIONS_CURSOR_FILE.write_text(
            json.dumps(
                {
                    "version": agentcat.CODEX_SESSIONS_CURSOR_VERSION - 1,
                    "files": {
                        str(path): {
                            "offset": path.stat().st_size,
                            "size": path.stat().st_size,
                            "mtime": path.stat().st_mtime,
                            "turns": 1,
                        }
                    },
                    "daily": {"2026-06-18": 999_999},
                    "hourly": {},
                    "modelDaily": {},
                    "modelClasses": {"gpt-5.4": {"inputTokens": 999_999}},
                    "projects": {},
                    "turns": 1,
                }
            ),
            encoding="utf-8",
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 15)
        self.assertNotIn(999_999, snapshot["dailyTokens"].values())

    def test_codex_sessions_jsonl_attributes_per_model_across_turn_contexts(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-b.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 10, "cached_input_tokens": 0,
                     "output_tokens": 5, "reasoning_output_tokens": 0},
                    now,
                ),
                {"type": "turn_context", "payload": {"model": "gpt-5.4-mini"}},
                self._token_count_event(
                    {"input_tokens": 7, "cached_input_tokens": 2,
                     "output_tokens": 3, "reasoning_output_tokens": 1},
                    now,
                ),
            ],
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["models"]["gpt-5.4"]["inputTokens"], 10)
        self.assertEqual(snapshot["models"]["gpt-5.4"]["outputTokens"], 5)
        # second turn switched model: uncached 5, output 3 (1 of it reasoning,
        # already counted inside output_tokens), cacheRead 2
        self.assertEqual(snapshot["models"]["gpt-5.4-mini"]["inputTokens"], 5)
        self.assertEqual(snapshot["models"]["gpt-5.4-mini"]["outputTokens"], 3)
        self.assertEqual(snapshot["models"]["gpt-5.4-mini"]["cacheReadInputTokens"], 2)

    def test_codex_sessions_snapshot_reads_archived_sessions_like_codexbar(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-active.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 10, "cached_input_tokens": 0,
                     "output_tokens": 0, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )
        self._write_codex_session(
            "rollout-archived.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 100, "cached_input_tokens": 25,
                     "output_tokens": 5, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
            archived=True,
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        source = str(snapshot["source"]).replace("\\", "/")
        self.assertIn("sessions/**/*.jsonl", source)
        self.assertIn("archived_sessions/**/*.jsonl", source)
        self.assertEqual(snapshot["tokens"]["all"], 115)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 85)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 25)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 5)

    def test_codex_sessions_jsonl_counts_total_token_usage_without_last_delta(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-total-only.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    None,
                    now,
                    total_usage={
                        "input_tokens": 100,
                        "cache_read_input_tokens": 20,
                        "output_tokens": 5,
                    },
                ),
                self._token_count_event(
                    None,
                    now,
                    total_usage={
                        "input_tokens": 250,
                        "cache_read_input_tokens": 50,
                        "output_tokens": 15,
                    },
                ),
            ],
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["inputTokens"], 200)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 50)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 15)
        self.assertEqual(snapshot["tokens"]["all"], 265)
        self.assertEqual(snapshot["models"]["gpt-5.4"]["totalTokens"], 265)

    def test_codex_sessions_jsonl_prefers_total_delta_when_last_replays_usage(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-total-delta.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 100, "cached_input_tokens": 0,
                     "output_tokens": 10, "reasoning_output_tokens": 0},
                    now,
                    total_usage={"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10},
                ),
                # Some Codex logs replay a broad last_token_usage block while
                # total_token_usage only advances by the smaller true delta.
                self._token_count_event(
                    {"input_tokens": 100, "cached_input_tokens": 0,
                     "output_tokens": 10, "reasoning_output_tokens": 0},
                    now,
                    total_usage={"input_tokens": 150, "cached_input_tokens": 0, "output_tokens": 15},
                ),
            ],
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["inputTokens"], 150)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 15)
        self.assertEqual(snapshot["tokens"]["all"], 165)

    def test_codex_sessions_jsonl_keeps_classes_but_sqlite_floors_period_totals(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-c.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 8, "cached_input_tokens": 0,
                     "output_tokens": 4, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )
        # Also drop a larger state.sqlite total. Codex can keep a full thread
        # total even when sessions JSONL/cursor coverage is partial, so period
        # totals must not get stranded on the smaller JSONL subtotal.
        self._write_codex_state(9999, now)

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        source = str(snapshot["source"]).replace("\\", "/")
        self.assertIn("sessions/**/*.jsonl", source)
        self.assertIn("state_5.sqlite", source)
        self.assertEqual(snapshot["tokens"]["all"], 9999)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 9999)
        # JSONL still supplies the precise class breakdown we do have.
        self.assertEqual(snapshot["tokens"]["inputTokens"], 8)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 4)
        self.assertIn("gpt-5.4", snapshot["models"])
        self.assertIn("gpt-old", snapshot["models"])
        self.assertEqual(snapshot["usageCoverage"]["status"], "local_reconciled")
        self.assertIn("sessions_jsonl", snapshot["usageCoverage"]["includedSources"])
        self.assertIn("state_sqlite", snapshot["usageCoverage"]["includedSources"])

    def test_codex_sqlite_floors_all_but_does_not_inflate_today(self) -> None:
        # Audit #1: state.sqlite holds each thread's LIFETIME total dated to its last
        # update. It may floor `all`, but must NOT be booked into today/week/daily —
        # doing so mis-dates a whole thread's history into one day (up to ~50x headline
        # inflation). today/week come from the accurate per-message JSONL only.
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-inflate.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 4, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )
        self._write_codex_state(9999, now)  # lifetime total dated today

        snap = agentcat.codex_snapshot()
        self.assertEqual(snap["tokens"]["all"], 9999)          # floored (correct)
        self.assertEqual(snap["tokens"]["today"], 12)          # NOT 9999 (audit #1)
        self.assertEqual(snap["tokens"]["week"], 12)
        self.assertLessEqual(sum(snap["dailyTokens"].values()), snap["tokens"]["all"])  # audit #9

    def test_pricing_prefix_requires_a_separator_boundary(self) -> None:
        # Audit #13: "gpt-4" must not price an unrelated "gpt-45…".
        table = {"gpt-4": {"input": 1.0, "output": 2.0}, "gpt-5.5": {"input": 3.0, "output": 4.0}}
        self.assertIsNotNone(agentcat._lookup_pricing("gpt-4-0613", table))       # boundary "-"
        self.assertIsNotNone(agentcat._lookup_pricing("gpt-5.5-codex", table))    # longest prefix
        self.assertIsNone(agentcat._lookup_pricing("gpt-45-turbo", table))        # no boundary → no match

    def test_build_snapshot_isolates_a_raising_provider(self) -> None:
        # Audit #14: one provider reader raising must not fail the whole snapshot.
        with patch.object(agentcat, "codex_snapshot", side_effect=RuntimeError("boom")):
            snap = agentcat.build_snapshot()
        self.assertEqual(snap["providers"]["codex"]["status"], "error")
        self.assertIn("boom", snap["providers"]["codex"].get("error", ""))
        # Other providers still present (not frozen out).
        self.assertIn("claude", snap["providers"])
        self.assertIn("gemini", snap["providers"])

    def test_events_db_uses_wal(self) -> None:
        # Audit #10: WAL so hook writers and the refresh-loop reader don't block/drop.
        agentcat.init_db()
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            mode = conn.execute("pragma journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_gemini_state_preserves_history_on_truncation(self) -> None:
        # Audit #2: truncating/rotating the telemetry log (e.g. reclaiming disk from a
        # multi-GB file) must NOT wipe accumulated week/month/all history.
        tel = agentcat.GEMINI_TELEMETRY
        cache = agentcat.GEMINI_USAGE_CACHE
        tel.parent.mkdir(parents=True, exist_ok=True)
        agentcat.save_gemini_usage_state(
            {
                "version": agentcat.GEMINI_USAGE_CACHE_VERSION,
                "source": str(tel),
                "offset": 5_000_000, "size": 5_000_000, "mtimeNs": 1,
                "tokenClasses": {"input": 999},
                "models": {"gemini-3-pro": {"input": 999}},
                "dailyTokens": {"2026-07-01": 999}, "hourlyTokens": {}, "modelDailyTokens": {},
                "events": 3, "identities": {"id1": {"amount": 999}},
            },
            cache_path=cache,
        )
        tel.write_text("x\n", encoding="utf-8")  # truncated to a much smaller file

        state = agentcat.load_gemini_usage_state(tel.stat(), telemetry_path=tel, cache_path=cache)
        self.assertEqual(state["tokenClasses"], {"input": 999})       # preserved, NOT wiped
        self.assertEqual(state["identities"], {"id1": {"amount": 999}})  # dedup map kept
        self.assertEqual(state["events"], 3)
        self.assertEqual(state["offset"], 0)                          # re-scan from start

    def test_codex_cursor_stops_at_incomplete_trailing_line(self) -> None:
        # Audit #8: a torn final line (writer mid-append) must not be counted or its
        # offset committed — else the turn is permanently skipped once completed.
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        path = self._write_codex_session(
            "rollout-torn.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event({"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 4, "reasoning_output_tokens": 0}, now),
            ],
        )
        torn = json.dumps(self._token_count_event({"input_tokens": 9999, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}, now))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(torn)  # deliberately NO trailing newline

        snap = agentcat.codex_sessions_snapshot()
        self.assertEqual(snap["tokens"]["all"], 12)  # only the complete turn; 9999 ignored

    def test_codex_secondary_paths_honor_codex_home(self) -> None:
        # Audit #11: reasoning-effort/auth readers ignored $CODEX_HOME (only the token
        # path honored it), so a custom CODEX_HOME silently read the wrong dir.
        home = self.root / "custom-codex"
        home.mkdir()
        (home / "config.toml").write_text('model_reasoning_effort = "high"\n', encoding="utf-8")
        (home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "x"}}), encoding="utf-8")
        with patch.dict(agentcat.os.environ, {"CODEX_HOME": str(home)}):
            self.assertEqual(agentcat.codex_config_reasoning_effort(), "high")
            self.assertIsNotNone(agentcat.read_codex_auth())

    def test_char_token_estimate_weights_cjk_higher_than_ascii(self) -> None:
        # Audit #12: CJK tokenizes ~2-4x denser than ASCII; a flat len/4 undercounts it.
        ascii_txt = "a" * 40
        cjk_txt = "가" * 40
        self.assertEqual(agentcat.char_token_estimate(ascii_txt), 10)  # 40/4
        self.assertGreater(agentcat.char_token_estimate(cjk_txt), agentcat.char_token_estimate(ascii_txt))
        self.assertGreaterEqual(agentcat.char_token_estimate(cjk_txt), 24)  # ~40/1.6

    def test_prune_events_drops_old_rows_keeps_recent(self) -> None:
        # Audit #5: events.sqlite is append-only otherwise.
        agentcat.init_db()
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            conn.execute(
                "insert into events(ts, provider, source, event_type, payload_json) values (?,?,?,?,?)",
                (now - 100 * 86400, "claude", "hook", "x", "{}"),  # old
            )
            conn.execute(
                "insert into events(ts, provider, source, event_type, payload_json) values (?,?,?,?,?)",
                (now, "claude", "hook", "x", "{}"),  # recent
            )
            conn.commit()
        deleted = agentcat.prune_events(max_age_days=45)
        self.assertEqual(deleted, 1)
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            remaining = conn.execute("select count(*) from events").fetchone()[0]
        self.assertEqual(remaining, 1)

    def test_snapshot_sections_filter_drops_what_the_caller_did_not_ask_for(self) -> None:
        """The menu bar polls every couple of seconds but only reads `activity`.

        The full payload is ~180KB on a machine with real history and
        `providers` is ~65% of it, so serving everything made the app decode 95%
        it never looked at — its largest sustained CPU cost. Envelope keys still
        ride along so the caller can tell which connector answered.
        """
        payload = {
            "schemaVersion": 1,
            "connectorVersion": "26.34.0",
            "generatedAt": "t",
            "servedAt": "t",
            "activity": {"status": "ok"},
            "events": {"n": 1},
            "providers": {"codex": {"tokens": {}}},
            "insights": {"a": 1},
        }

        slim = agentcat.filter_snapshot_sections(payload, "activity,events")

        self.assertIn("activity", slim)
        self.assertIn("events", slim)
        self.assertNotIn("providers", slim)
        self.assertNotIn("insights", slim)
        self.assertEqual(slim["connectorVersion"], "26.34.0")
        self.assertEqual(slim["schemaVersion"], 1)

    def test_snapshot_sections_filter_falls_back_to_the_full_payload(self) -> None:
        """Both directions of the version skew have to keep working.

        An old app sends no `sections` and must still get everything; a new app
        asking an old connector gets the full payload and ignores the extra. A
        request naming only unknown sections would otherwise return a
        200 carrying no data at all, which reads as a healthy empty machine.
        """
        payload = {"schemaVersion": 1, "activity": {"status": "ok"}, "providers": {"codex": {}}}

        self.assertEqual(agentcat.filter_snapshot_sections(payload, ""), payload)
        self.assertEqual(agentcat.filter_snapshot_sections(payload, "   "), payload)
        self.assertEqual(agentcat.filter_snapshot_sections(payload, "nonexistent"), payload)

    def test_terminal_activity_error_path_populates_runtime_modes(self) -> None:
        # Audit #6: the wasted eager runtimeModes query was removed from the initializer;
        # the ps-error path must still populate it (it's the only place it's needed there).
        if agentcat.IS_WINDOWS:
            self.skipTest("posix ps path")
        from unittest.mock import patch as _p
        with _p.object(agentcat.subprocess, "run", side_effect=RuntimeError("no ps")):
            act = agentcat.terminal_activity_snapshot()
        self.assertEqual(act["status"], "error")
        self.assertIn("runtimeModes", act)

    def test_build_snapshot_serializes_concurrent_builds(self) -> None:
        # Audit #4: two interleaved builds re-book the same projectsDaily delta. The lock
        # must guarantee only one build body runs at a time.
        import threading
        import time as _time
        state = {"active": 0, "max": 0}
        guard = threading.Lock()

        def slow_impl() -> dict:
            with guard:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            _time.sleep(0.05)
            with guard:
                state["active"] -= 1
            return {}

        with patch.object(agentcat, "_build_snapshot_impl", side_effect=slow_impl):
            threads = [threading.Thread(target=agentcat.build_snapshot) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(state["max"], 1)  # never two builds concurrently

    def test_snapshot_for_http_serves_cache_without_rebuilding(self) -> None:
        # Cold start (#3) relies on this: bind first, serve the cached latest-snapshot.json
        # instantly instead of blocking a request on a fresh multi-GB build.
        agentcat.write_json_atomic(
            agentcat.LATEST_SNAPSHOT,
            {"schemaVersion": 1, "providers": {"codex": {"status": "ok"}}},
        )
        agentcat.initialize_http_snapshot_cache()
        with patch.object(agentcat, "_build_snapshot_impl", side_effect=AssertionError("must not rebuild")), \
             patch.object(agentcat, "refresh_activity_if_stale"), \
             patch.object(agentcat, "read_json", side_effect=AssertionError("must not read")):
            snap = json.loads(b"".join(agentcat.snapshot_for_http()))
        self.assertIn("servedAt", snap)
        self.assertEqual(snap["providers"]["codex"]["status"], "ok")

    def test_codexbar_cost_cache_floors_codex_totals_when_larger(self) -> None:
        today = dt.datetime.now().date().isoformat()
        cache_dir = agentcat.HOME / "Library" / "Caches" / "CodexBar" / "cost-usage"
        cache_dir.mkdir(parents=True)
        (cache_dir / "codex-v8.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "producerKey": "codex:cu:test",
                    "lastScanUnixMs": int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
                    "days": {
                        today: {
                            "gpt-5.5": [1_000, 2_000, 300],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self._write_codex_session(
            "rollout-cache-floor.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.5"}},
                self._token_count_event(
                    {"input_tokens": 10, "cached_input_tokens": 0,
                     "output_tokens": 0, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 3_300)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 1_000)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 2_000)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 300)
        self.assertEqual(snapshot["externalReconciled"]["strategy"], "codexbar_cost_cache_floor")
        self.assertEqual(snapshot["usageCoverage"]["status"], "local_reconciled_with_codexbar_cache")
        self.assertIn("codexbar_cost_cache", snapshot["usageCoverage"]["includedSources"])

    def test_codex_sqlite_snapshot_reads_new_sqlite_subdirectory(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        db_path = self._write_codex_state(777, now, sqlite_subdir=True)

        snapshot = agentcat.codex_sqlite_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["source"], db_path.name)
        self.assertEqual(snapshot["tokens"]["all"], 777)
        self.assertEqual(snapshot["projects"]["status"], "ok")

    def test_codex_snapshot_rebuilds_stale_partial_sessions_cursor(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        path = self._write_codex_session(
            "rollout-stale.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 20_000_000, "cached_input_tokens": 0,
                     "output_tokens": 0, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )
        stat = path.stat()
        agentcat.CODEX_SESSIONS_CURSOR_FILE.write_text(
            json.dumps(
                {
                    "version": agentcat.CODEX_SESSIONS_CURSOR_VERSION,
                    "files": {
                        str(path): {
                            "offset": stat.st_size,
                            "mtime": stat.st_mtime,
                            "size": stat.st_size,
                            "turns": 1,
                            "lastModel": "gpt-5.4",
                        }
                    },
                    "daily": {dt.datetime.now().date().isoformat(): 10},
                    "hourly": {},
                    "modelDaily": {"gpt-5.4": {dt.datetime.now().date().isoformat(): 10}},
                    "modelClasses": {"gpt-5.4": {"inputTokens": 10}},
                    "projects": {},
                    "turns": 1,
                }
            ),
            encoding="utf-8",
        )
        self._write_codex_state(20_000_000, now)

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["tokens"]["all"], 20_000_000)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 20_000_000)
        self.assertEqual(snapshot["models"]["gpt-5.4"]["inputTokens"], 20_000_000)

    def test_codex_sessions_without_token_events_falls_back_to_sqlite(self) -> None:
        # Session file with a turn_context but no token_count -> must fall back.
        self._write_codex_session(
            "rollout-empty.jsonl",
            [{"type": "turn_context", "payload": {"model": "gpt-5.4"}}],
        )
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        db_path = agentcat.HOME / ".codex" / "state_test.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("create table threads(tokens_used integer, model text, updated_at text)")
            conn.execute(
                "insert into threads(tokens_used, model, updated_at) values (?, ?, ?)",
                (55, "gpt-old", now),
            )
            conn.commit()

        snapshot = agentcat.codex_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        # Fell back to the sqlite path.
        self.assertTrue(str(snapshot["source"]).endswith("state_test.sqlite"))
        self.assertEqual(snapshot["tokens"]["all"], 55)

    def test_codex_sessions_cursor_carries_model_across_zero_turn_scan(self) -> None:
        # A `codex exec` session is typically first scanned right after its
        # turn_context and before its first token_count. That zero-turn scan
        # must still persist lastModel, or every later turn is "unknown".
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        path = self._write_codex_session(
            "rollout-zero-turn.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "zero-turn"}},
                {"type": "turn_context", "payload": {"model": "gpt-5.5"}},
            ],
        )
        first = agentcat.codex_snapshot()
        self.assertEqual(int(first["tokens"].get("all") or 0), 0)

        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    self._token_count_event(
                        {"input_tokens": 30, "cached_input_tokens": 0,
                         "output_tokens": 12, "reasoning_output_tokens": 0},
                        now,
                    )
                )
                + "\n"
            )
        second = agentcat.codex_snapshot()
        self.assertEqual(second["tokens"]["all"], 42)
        self.assertEqual(second["models"]["gpt-5.5"]["all"], 42)
        self.assertNotIn("unknown", second["models"])

    def test_codex_sessions_cursor_dedupes_on_reread(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        path = self._write_codex_session(
            "rollout-d.jsonl",
            [
                {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                self._token_count_event(
                    {"input_tokens": 10, "cached_input_tokens": 0,
                     "output_tokens": 0, "reasoning_output_tokens": 0},
                    now,
                ),
            ],
        )

        first = agentcat.codex_snapshot()
        self.assertEqual(first["tokens"]["all"], 10)

        # Re-read with no file change: cursor must prevent double counting.
        second = agentcat.codex_snapshot()
        self.assertEqual(second["tokens"]["all"], 10)

        # Append a new token_count turn and re-read: only the delta is added,
        # and the model attribution survives across the incremental read.
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    self._token_count_event(
                        {"input_tokens": 5, "cached_input_tokens": 0,
                         "output_tokens": 0, "reasoning_output_tokens": 0},
                        now,
                    )
                )
                + "\n"
            )
        third = agentcat.codex_snapshot()
        self.assertEqual(third["tokens"]["all"], 15)
        self.assertEqual(third["models"]["gpt-5.4"]["inputTokens"], 15)
        self.assertNotIn("unknown", third["models"])

    def test_claude_snapshot_adds_periods_to_daily_model_tokens(self) -> None:
        claude_dir = agentcat.HOME / ".claude"
        claude_dir.mkdir(parents=True)
        # Claude dailyModelTokens dates are LOCAL calendar days, and periods
        # bucket "today" on the local date — so the fixture must use the local
        # date, not UTC (which only coincide outside the KST-morning window).
        today = dt.datetime.now().date()
        old = today - dt.timedelta(days=45)
        stats = {
            "dailyModelTokens": [
                {
                    "date": today.isoformat(),
                    "tokensByModel": {
                        "claude-sonnet-4-6": 100,
                        "unknown": 9,
                    },
                },
                {
                    "date": old.isoformat(),
                    "tokensByModel": {
                        "claude-sonnet-4-6": 50,
                    },
                },
            ]
        }
        (claude_dir / "stats-cache.json").write_text(json.dumps(stats), encoding="utf-8")

        snapshot = agentcat.claude_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["today"], 109)
        self.assertEqual(snapshot["tokens"]["week"], 109)
        self.assertEqual(snapshot["tokens"]["all"], 159)
        self.assertEqual(snapshot["models"]["claude-sonnet-4-6"]["today"], 100)
        self.assertEqual(snapshot["models"]["claude-sonnet-4-6"]["week"], 100)
        self.assertEqual(snapshot["models"]["claude-sonnet-4-6"]["all"], 150)
        self.assertEqual(snapshot["models"]["unknown"]["week"], 9)

    def test_periods_today_matches_daily_today_across_utc_local_boundary(self) -> None:
        # Regression: add_to_periods bucketed "today" on the UTC date while
        # add_to_daily buckets on the LOCAL date. Near midnight (when UTC and
        # local calendar dates differ) the period "today" total and the daily
        # today bucket disagreed. Both must now key on the LOCAL date.
        import os
        import time

        if not hasattr(time, "tzset"):
            self.skipTest("requires POSIX tzset")

        old_tz = os.environ.get("TZ")
        # UTC+14: an instant at 23:00 UTC lands on the *next* local calendar day,
        # so its UTC date and local date differ.
        os.environ["TZ"] = "Pacific/Kiritimati"
        time.tzset()
        try:
            fixed_now = dt.datetime(2026, 6, 18, 23, 30, tzinfo=dt.timezone.utc)
            # An event 30 minutes earlier: still the same LOCAL "today" as now,
            # but its UTC date (2026-06-18) differs from the local date
            # (2026-06-19).
            when = dt.datetime(2026, 6, 18, 23, 0, tzinfo=dt.timezone.utc)
            self.assertNotEqual(when.date(), when.astimezone().date())
            self.assertEqual(when.astimezone().date(), fixed_now.astimezone().date())

            class _FixedNow(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_now if tz is None else fixed_now.astimezone(tz)

            periods: dict = {}
            daily: dict = {}
            with patch.object(agentcat.dt, "datetime", _FixedNow):
                agentcat.add_to_periods(periods, 100, when)
                agentcat.add_to_daily(daily, 100, when)
                today_key = agentcat.day_key_for_timestamp(fixed_now)

            # The event counts toward "today" (local) in periods...
            self.assertEqual(periods["today"], 100)
            # ...and lands in the local today bucket of daily, and they agree.
            self.assertEqual(daily[today_key], 100)
            self.assertEqual(periods["today"], daily[today_key])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_periods_from_daily_tokens_uses_only_local_today(self) -> None:
        import os
        import time

        if not hasattr(time, "tzset"):
            self.skipTest("requires POSIX tzset")

        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Pacific/Kiritimati"
        time.tzset()
        try:
            fixed_now = dt.datetime(2026, 6, 18, 23, 30, tzinfo=dt.timezone.utc)
            utc_today = fixed_now.date().isoformat()
            local_today = agentcat.day_key_for_timestamp(fixed_now)
            self.assertNotEqual(utc_today, local_today)

            class _FixedNow(dt.datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_now if tz is None else fixed_now.astimezone(tz)

            with patch.object(agentcat.dt, "datetime", _FixedNow):
                periods = agentcat.periods_from_daily_tokens({utc_today: 100, local_today: 20})

            self.assertEqual(periods["today"], 20)
            self.assertEqual(periods["week"], 120)
            self.assertEqual(periods["month"], 120)
            self.assertEqual(periods["all"], 120)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_claude_snapshot_prefers_jsonl_usage_over_stale_stats_cache(self) -> None:
        claude_dir = agentcat.HOME / ".claude"
        claude_dir.mkdir(parents=True)
        project_dir = agentcat.CLAUDE_PROJECTS_DIR / "test-project"
        project_dir.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        old = now - dt.timedelta(days=40)
        (claude_dir / "stats-cache.json").write_text(
            json.dumps(
                {
                    "dailyModelTokens": [
                        {
                            "date": old.date().isoformat(),
                            "tokensByModel": {"claude-sonnet-4-6": 999},
                        }
                    ],
                    "modelUsage": {
                        "claude-sonnet-4-6": {
                            "inputTokens": 999,
                            "outputTokens": 999,
                            "totalTokens": 1998,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (project_dir / "session.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": now.isoformat().replace("+00:00", "Z"),
                    "cwd": str(agentcat.HOME / "repo"),
                    "message": {
                        "model": "claude-sonnet-4-6",
                        "usage": {
                            "input_tokens": 1,
                            "output_tokens": 2,
                            "cache_read_input_tokens": 3,
                            "cache_creation": {
                                "ephemeral_1h_input_tokens": 4,
                                "ephemeral_5m_input_tokens": 5,
                            },
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        agentcat.JOURNAL_CURSOR_FILE.parent.mkdir(parents=True, exist_ok=True)
        agentcat.JOURNAL_CURSOR_FILE.write_text(
            json.dumps({"offsets": {str(project_dir / "session.jsonl"): 999999}, "totals": {}}),
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["inputTokens"], 1)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 2)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 3)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 9)
        self.assertEqual(snapshot["tokens"]["today"], 15)
        self.assertEqual(snapshot["tokens"]["week"], 15)
        self.assertEqual(snapshot["tokens"]["month"], 15)
        self.assertEqual(snapshot["tokens"]["all"], 1014)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 1014)
        self.assertEqual(snapshot["dailyTokens"][now.astimezone().date().isoformat()], 15)
        self.assertEqual(sum(snapshot["hourlyTokens"].values()), 15)
        model = snapshot["models"]["claude-sonnet-4-6"]
        self.assertEqual(model["inputTokens"], 1)
        self.assertEqual(model["outputTokens"], 2)
        self.assertEqual(model["cacheReadInputTokens"], 3)
        self.assertEqual(model["cacheCreationInputTokens"], 9)
        self.assertEqual(model["today"], 15)
        self.assertEqual(model["week"], 15)
        self.assertEqual(model["all"], 15)
        self.assertEqual(snapshot["projects"]["items"][0]["tokens"], 15)

    def test_claude_snapshot_reads_desktop_local_agent_usage_allowlist(self) -> None:
        project_dir = (
            agentcat.HOME
            / "Library"
            / "Application Support"
            / "Claude"
            / "local-agent-mode-sessions"
            / "account"
            / "workspace"
            / "local-session"
            / ".claude"
            / "projects"
            / "desktop-project"
        )
        project_dir.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        session_path = project_dir / "session.jsonl"
        session_path.write_text(
            json.dumps(
                {
                    "timestamp": now.isoformat().replace("+00:00", "Z"),
                    "cwd": "/Users/tester/work/desktop-app",
                    "requestId": "desktop_req_1",
                    "message": {
                        "id": "desktop_msg_1",
                        "model": "claude-sonnet-4-6",
                        "content": [
                            {"type": "text", "text": "must never be emitted"},
                            {"type": "tool_use", "input": {"prompt": "must never be emitted"}},
                        ],
                        "usage": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cache_read_input_tokens": 30,
                            "cache_creation_input_tokens": 40,
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["inputTokens"], 100)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 20)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 30)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 40)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 190)
        self.assertEqual(snapshot["models"]["claude-sonnet-4-6"]["all"], 190)
        self.assertEqual(snapshot["projects"]["items"][0]["tokens"], 190)
        cursor = json.loads(agentcat.JOURNAL_CURSOR_FILE.read_text(encoding="utf-8"))
        self.assertIn(str(session_path), cursor["offsets"])
        self.assertNotIn("must never be emitted", json.dumps(cursor, ensure_ascii=False))

    @staticmethod
    def _claude_usage_event(now: dt.datetime, request_id: str, message_id: str,
                            input_tokens: int) -> str:
        return json.dumps(
            {
                "timestamp": now.isoformat().replace("+00:00", "Z"),
                "cwd": "/Users/tester/work/proj",
                "requestId": request_id,
                "message": {
                    "id": message_id,
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                },
            }
        ) + "\n"

    def test_claude_snapshot_usage_by_source_splits_cli_and_desktop(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)

        cli_dir = agentcat.CLAUDE_PROJECTS_DIR / "cli-project"
        cli_dir.mkdir(parents=True)
        (cli_dir / "session.jsonl").write_text(
            self._claude_usage_event(now, "cli_req_1", "cli_msg_1", 100),
            encoding="utf-8",
        )

        desktop_dir = (
            agentcat.HOME
            / "Library"
            / "Application Support"
            / "Claude"
            / "local-agent-mode-sessions"
            / "account"
            / "workspace"
            / "local-session"
            / ".claude"
            / "projects"
            / "desktop-project"
        )
        desktop_dir.mkdir(parents=True)
        (desktop_dir / "session.jsonl").write_text(
            self._claude_usage_event(now, "app_req_1", "app_msg_1", 40),
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        by_source = snapshot["usageBySource"]
        self.assertEqual(by_source["status"], "ok")
        self.assertEqual(by_source["units"], "tokens")
        self.assertEqual(by_source["source"], "claude-journal-split")
        self.assertEqual(by_source["bySurface"], {"cli": 100, "app": 40})
        # Additive contract: existing fields stay intact and unchanged.
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["totalTokens"], 140)

    def test_claude_usage_by_source_reattributes_desktop_launched_cli_sessions(self) -> None:
        # The desktop app runs embedded Claude Code whose journal lands in the
        # shared CLI dir; its claude-code-sessions index carries the session's
        # cliSessionId. That journal must count as "app", not "cli".
        now = dt.datetime.now(dt.timezone.utc)
        desktop_session_id = "22e8e2ec-c639-4373-990e-4242f7e3f846"

        cli_dir = agentcat.CLAUDE_PROJECTS_DIR / "mixed-project"
        cli_dir.mkdir(parents=True)
        # A normal CLI session and a desktop-launched one, both in the CLI dir.
        (cli_dir / "plain-cli.jsonl").write_text(
            self._claude_usage_event(now, "cli_r", "cli_m", 70), encoding="utf-8",
        )
        (cli_dir / f"{desktop_session_id}.jsonl").write_text(
            self._claude_usage_event(now, "dt_r", "dt_m", 30), encoding="utf-8",
        )

        sessions_dir = (
            agentcat.HOME / "Library" / "Application Support" / "Claude"
            / "claude-code-sessions" / "acct" / "ws"
        )
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "local_x.json").write_text(
            json.dumps({"sessionId": "local_x", "cliSessionId": desktop_session_id, "cwd": "/x"}),
            encoding="utf-8",
        )

        by_source = agentcat.claude_snapshot()["usageBySource"]
        # 70 stays CLI, the 30 desktop-launched session moves to app.
        self.assertEqual(by_source["bySurface"], {"cli": 70, "app": 30})

    def test_claude_snapshot_usage_by_source_omits_app_without_desktop_root(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        cli_dir = agentcat.CLAUDE_PROJECTS_DIR / "cli-only-project"
        cli_dir.mkdir(parents=True)
        (cli_dir / "session.jsonl").write_text(
            self._claude_usage_event(now, "cli_req_2", "cli_msg_2", 70),
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        by_source = snapshot["usageBySource"]
        self.assertEqual(by_source["status"], "ok")
        self.assertEqual(by_source["bySurface"], {"cli": 70})
        self.assertNotIn("app", by_source["bySurface"])

    def test_claude_usage_by_source_recomputes_only_when_files_change(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        cli_dir = agentcat.CLAUDE_PROJECTS_DIR / "cache-project"
        cli_dir.mkdir(parents=True)
        session = cli_dir / "session.jsonl"
        session.write_text(
            self._claude_usage_event(now, "cache_req_1", "cache_msg_1", 50),
            encoding="utf-8",
        )

        first = agentcat.claude_usage_by_source()
        self.assertEqual(first["bySurface"], {"cli": 50})
        # Unchanged files → the memoized value is returned on the next tick.
        self.assertEqual(agentcat.claude_usage_by_source()["bySurface"], {"cli": 50})

        # Appending grows the file (size + mtime change) → cache invalidates and
        # the token total re-scans.
        with session.open("a", encoding="utf-8") as fh:
            fh.write(self._claude_usage_event(now, "cache_req_2", "cache_msg_2", 30))
        self.assertEqual(agentcat.claude_usage_by_source()["bySurface"], {"cli": 80})

    def test_claude_usage_by_source_reads_only_appended_lines(self) -> None:
        # Issue #15: during an active Claude session one journal changes every
        # tick. Only that journal's new bytes may be read, never the corpus.
        now = dt.datetime.now(dt.timezone.utc)
        project = agentcat.CLAUDE_PROJECTS_DIR / "busy-project"
        project.mkdir(parents=True)
        active = project / "active.jsonl"
        idle = project / "idle.jsonl"
        active.write_text(
            self._claude_usage_event(now, "a1", "a1", 10) + self._claude_usage_event(now, "a2", "a2", 20),
            encoding="utf-8",
        )
        idle.write_text(self._claude_usage_event(now, "i1", "i1", 5), encoding="utf-8")

        parsed: List[int] = []
        opened: List[str] = []
        real_parse = agentcat.parse_claude_usage_line
        real_read = agentcat._read_claude_journal_tokens

        def counting_parse(obj):
            parsed.append(1)
            return real_parse(obj)

        def counting_read(path, offset):
            opened.append(path.name)
            return real_read(path, offset)

        def tick():
            parsed.clear()
            opened.clear()
            with patch.object(agentcat, "parse_claude_usage_line", side_effect=counting_parse), \
                patch.object(agentcat, "_read_claude_journal_tokens", side_effect=counting_read):
                return agentcat.claude_usage_by_source()["bySurface"]

        self.assertEqual(tick(), {"cli": 35})
        self.assertEqual(len(parsed), 3)
        self.assertEqual(sorted(opened), ["active.jsonl", "idle.jsonl"])

        # Nothing changed: no journal is opened or parsed.
        self.assertEqual(tick(), {"cli": 35})
        self.assertEqual((len(parsed), opened), (0, []))

        # One append: only that file is opened, and only the new line parsed.
        with active.open("a", encoding="utf-8") as fh:
            fh.write(self._claude_usage_event(now, "a3", "a3", 7))
        self.assertEqual(tick(), {"cli": 42})
        self.assertEqual((len(parsed), opened), (1, ["active.jsonl"]))

        # A half-written line is not counted twice once the writer finishes it.
        line = self._claude_usage_event(now, "a4", "a4", 100)
        with active.open("a", encoding="utf-8") as fh:
            fh.write(line[:20])
        self.assertEqual(tick(), {"cli": 42})
        with active.open("a", encoding="utf-8") as fh:
            fh.write(line[20:])
        self.assertEqual(tick(), {"cli": 142})
        self.assertEqual(opened, ["active.jsonl"])
        self.assertEqual(tick(), {"cli": 142})
        self.assertEqual((len(parsed), opened), (0, []))

        # A rewritten (shrunk) journal is re-read from the start.
        active.write_text(self._claude_usage_event(now, "b1", "b1", 1), encoding="utf-8")
        self.assertEqual(tick(), {"cli": 6})

        # A deleted journal drops out of the total and the memo.
        idle.unlink()
        self.assertEqual(tick(), {"cli": 1})
        self.assertNotIn(str(idle), agentcat._CLAUDE_SOURCE_FILE_MEMO)

    def test_claude_split_rereads_a_replaced_or_rewritten_journal(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        project = agentcat.CLAUDE_PROJECTS_DIR / "rewrite-project"
        project.mkdir(parents=True)
        journal = project / "session.jsonl"
        journal.write_text(
            self._claude_usage_event(now, "r1", "r1", 10) + self._claude_usage_event(now, "r2", "r2", 20),
            encoding="utf-8",
        )
        self.assertEqual(agentcat.claude_usage_by_source()["bySurface"], {"cli": 30})

        # Replaced by a different, larger file (new inode): not an append.
        replacement = project / "session.jsonl.new"
        replacement.write_text(
            "".join(self._claude_usage_event(now, f"n{i}", f"n{i}", 1) for i in range(5)),
            encoding="utf-8",
        )
        os.replace(replacement, journal)
        self.assertEqual(agentcat.claude_usage_by_source()["bySurface"], {"cli": 5})

        # Rewritten in place, larger, with no newline where the last counted
        # line used to end: re-read from the start.
        memo = agentcat._CLAUDE_SOURCE_FILE_MEMO[str(journal)]
        offset = memo[3]
        body = self._claude_usage_event(now, "w1", "w1", 7)
        while len(body.encode()) < offset + 10:
            body = body.rstrip("\n") + " " * 50 + "\n"
        body = body + self._claude_usage_event(now, "w2", "w2", 9)
        self.assertNotEqual(body.encode()[offset - 1:offset], b"\n")
        with journal.open("r+b") as fh:
            fh.write(body.encode())
            fh.truncate()
        self.assertEqual(agentcat._CLAUDE_SOURCE_FILE_MEMO[str(journal)][0], journal.stat().st_ino)
        self.assertEqual(agentcat.claude_usage_by_source()["bySurface"], {"cli": 16})

    def test_desktop_session_index_is_parsed_only_when_it_changes(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        desktop_sid = "5f0c2a8e-1111-4222-8333-944455556666"
        project = agentcat.CLAUDE_PROJECTS_DIR / "shared"
        project.mkdir(parents=True)
        (project / f"{desktop_sid}.jsonl").write_text(
            self._claude_usage_event(now, "d1", "d1", 30), encoding="utf-8",
        )
        (project / "cli-only.jsonl").write_text(
            self._claude_usage_event(now, "c1", "c1", 70), encoding="utf-8",
        )
        sessions = agentcat.HOME / "Library" / "Application Support" / "Claude" / "claude-code-sessions" / "acct"
        sessions.mkdir(parents=True)
        (sessions / "other.json").write_text(json.dumps({"cliSessionId": "not-a-journal"}), encoding="utf-8")

        index_reads: List[str] = []
        journal_reads: List[str] = []
        real_index = agentcat._claude_desktop_session_id_from_file
        real_read = agentcat._read_claude_journal_tokens

        def counting_index(path):
            index_reads.append(path.name)
            return real_index(path)

        def counting_read(path, offset):
            journal_reads.append(path.name)
            return real_read(path, offset)

        def tick():
            index_reads.clear()
            journal_reads.clear()
            with patch.object(agentcat, "_claude_desktop_session_id_from_file", side_effect=counting_index), \
                patch.object(agentcat, "_read_claude_journal_tokens", side_effect=counting_read):
                return agentcat.claude_usage_by_source()["bySurface"]

        self.assertEqual(tick(), {"cli": 100})
        self.assertEqual(index_reads, ["other.json"])

        self.assertEqual(tick(), {"cli": 100})
        self.assertEqual((index_reads, journal_reads), ([], []))

        # A new desktop index entry re-parses only that file and moves the
        # matching journal to "app" without re-reading the journal itself.
        (sessions / "local_new.json").write_text(json.dumps({"cliSessionId": desktop_sid}), encoding="utf-8")
        self.assertEqual(tick(), {"cli": 70, "app": 30})
        self.assertEqual((index_reads, journal_reads), (["local_new.json"], []))

    def test_codexbar_cost_cache_floors_claude_totals_when_larger(self) -> None:
        today = dt.datetime.now().date().isoformat()
        cache_dir = agentcat.HOME / "Library" / "Caches" / "CodexBar" / "cost-usage"
        cache_dir.mkdir(parents=True)
        (cache_dir / "claude-v2.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "lastScanUnixMs": int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
                    "days": {
                        today: {
                            "claude-sonnet-4-6": [100, 40, 20],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["all"], 160)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 100)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 40)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 20)
        self.assertEqual(snapshot["reconciled"]["strategy"], "codexbar_claude_cost_cache_floor")
        self.assertEqual(snapshot["usageCoverage"]["codexbarCostCache"]["includedAsFloor"], True)

    def test_claude_snapshot_deduplicates_repeated_request_usage(self) -> None:
        project_dir = agentcat.CLAUDE_PROJECTS_DIR / "test-project"
        project_dir.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        base_event = {
            "timestamp": now.isoformat().replace("+00:00", "Z"),
            "cwd": str(agentcat.HOME / "repo"),
            "requestId": "req_1",
            "uuid": "line_1",
            "message": {
                "id": "msg_1",
                "model": "claude-opus-4-7",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "cache_creation": {
                        "ephemeral_1h_input_tokens": 40,
                        "ephemeral_5m_input_tokens": 50,
                    },
                },
            },
        }
        repeated = dict(base_event)
        repeated["uuid"] = "line_2"
        smaller_repeat = json.loads(json.dumps(base_event))
        smaller_repeat["uuid"] = "line_3"
        smaller_repeat["message"]["usage"]["cache_read_input_tokens"] = 5
        distinct = json.loads(json.dumps(base_event))
        distinct["requestId"] = "req_2"
        distinct["uuid"] = "line_4"
        distinct["message"]["id"] = "msg_2"
        distinct["message"]["usage"] = {
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_read_input_tokens": 3,
            "cache_creation_input_tokens": 4,
        }
        (project_dir / "session.jsonl").write_text(
            "\n".join(json.dumps(item) for item in [base_event, repeated, smaller_repeat, distinct]) + "\n",
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()

        self.assertEqual(snapshot["tokens"]["inputTokens"], 11)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 22)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 33)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 94)
        self.assertEqual(snapshot["tokens"]["all"], 160)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 160)
        self.assertEqual(snapshot["projects"]["items"][0]["tokens"], 160)
        self.assertEqual(snapshot["models"]["claude-opus-4-7"]["all"], 160)

    def test_claude_snapshot_rebuilds_legacy_cursor_for_dedupe_records(self) -> None:
        project_dir = agentcat.CLAUDE_PROJECTS_DIR / "test-project"
        project_dir.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        event = {
            "timestamp": now.isoformat().replace("+00:00", "Z"),
            "cwd": str(agentcat.HOME / "repo"),
            "requestId": "req_legacy",
            "uuid": "line_1",
            "message": {
                "id": "msg_legacy",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 11,
                    "cache_read_input_tokens": 13,
                    "cache_creation_input_tokens": 17,
                },
            },
        }
        duplicate = json.loads(json.dumps(event))
        duplicate["uuid"] = "line_2"
        session_path = project_dir / "session.jsonl"
        session_path.write_text(
            "\n".join(json.dumps(item) for item in [event, duplicate]) + "\n",
            encoding="utf-8",
        )
        agentcat.JOURNAL_CURSOR_FILE.parent.mkdir(parents=True, exist_ok=True)
        agentcat.JOURNAL_CURSOR_FILE.write_text(
            json.dumps(
                {
                    "version": 2,
                    "offsets": {str(session_path): session_path.stat().st_size},
                    "totals": {
                        "all_input": 7000,
                        "all_output": 11000,
                        "all_cacheRead": 13000,
                        "all_cacheWrite_1h": 17000,
                    },
                    "projects": {str(agentcat.HOME / "repo"): {"tokens": 48000}},
                    "dailyTokens": {now.astimezone().date().isoformat(): 48000},
                    "hourlyTokens": {},
                    "models": {"claude-sonnet-4-6": {"all": 48000, "totalTokens": 48000}},
                }
            ),
            encoding="utf-8",
        )

        snapshot = agentcat.claude_snapshot()
        rebuilt_cursor = json.loads(agentcat.JOURNAL_CURSOR_FILE.read_text(encoding="utf-8"))

        self.assertEqual(snapshot["tokens"]["inputTokens"], 7)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 11)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 13)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 17)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 48)
        self.assertEqual(snapshot["projects"]["items"][0]["tokens"], 48)
        self.assertEqual(snapshot["models"]["claude-sonnet-4-6"]["all"], 48)
        self.assertEqual(rebuilt_cursor["version"], agentcat.CLAUDE_JOURNAL_CURSOR_VERSION)
        self.assertIn("request:req_legacy", rebuilt_cursor["usageRecords"])

    @staticmethod
    def _project_daily_providers(tokens: int, path: str = "/Users/tester/work/repo") -> dict:
        return {
            "claude": {
                "status": "ok",
                "projects": {
                    "status": "ok",
                    "items": [
                        {
                            "id": path,
                            "path": path,
                            "name": agentcat.display_project_name(path),
                            "tokens": tokens,
                        }
                    ],
                },
            }
        }

    def test_project_daily_books_cumulative_growth_to_local_today(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).astimezone().date().isoformat()

        first = agentcat.update_project_daily(self._project_daily_providers(100))
        second = agentcat.update_project_daily(self._project_daily_providers(160))

        self.assertEqual(first, {})
        self.assertEqual(second, {today: {"repo": 60}})
        ledger = json.loads(agentcat.project_daily_file().read_text(encoding="utf-8"))
        self.assertEqual(ledger, {today: {"repo": 60}})
        self.assertNotIn("/Users/tester/work/repo", ledger[today])
        state = json.loads(agentcat.project_daily_state_file().read_text(encoding="utf-8"))
        self.assertEqual(state["baselines"]["claude|/Users/tester/work/repo"], 160)

    def test_project_daily_counter_reset_books_no_negative_delta(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).astimezone().date().isoformat()
        agentcat.update_project_daily(self._project_daily_providers(100))
        agentcat.update_project_daily(self._project_daily_providers(160))

        after_reset = agentcat.update_project_daily(self._project_daily_providers(40))
        resumed = agentcat.update_project_daily(self._project_daily_providers(50))

        self.assertEqual(after_reset, {today: {"repo": 60}})
        self.assertEqual(resumed, {today: {"repo": 70}})
        state = json.loads(agentcat.project_daily_state_file().read_text(encoding="utf-8"))
        self.assertEqual(state["baselines"]["claude|/Users/tester/work/repo"], 50)

    def test_project_daily_sums_provider_deltas_into_one_label(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).astimezone().date().isoformat()
        path = "/Users/tester/work/repo"

        def providers(claude_tokens: int, codex_tokens: int) -> dict:
            merged = self._project_daily_providers(claude_tokens, path)
            merged["codex"] = self._project_daily_providers(codex_tokens, path)["claude"]
            return merged

        agentcat.update_project_daily(providers(100, 30))
        booked = agentcat.update_project_daily(providers(150, 50))

        self.assertEqual(booked, {today: {"repo": 70}})

    def test_project_daily_prunes_days_beyond_retention(self) -> None:
        today_date = dt.datetime.now(dt.timezone.utc).astimezone().date()
        old_day = (today_date - dt.timedelta(days=agentcat.PROJECT_DAILY_RETENTION_DAYS + 5)).isoformat()
        kept_day = (today_date - dt.timedelta(days=30)).isoformat()
        agentcat.write_json_atomic(
            agentcat.project_daily_file(),
            {old_day: {"repo": 5}, kept_day: {"repo": 7}, "not-a-day": {"repo": 9}},
        )

        snapshot_slice = agentcat.update_project_daily({})

        ledger = json.loads(agentcat.project_daily_file().read_text(encoding="utf-8"))
        self.assertEqual(ledger, {kept_day: {"repo": 7}})
        self.assertEqual(snapshot_slice, {})

    def test_project_daily_snapshot_slice_is_capped_to_fourteen_days(self) -> None:
        today_date = dt.datetime.now(dt.timezone.utc).astimezone().date()
        inside = (today_date - dt.timedelta(days=agentcat.PROJECT_DAILY_SNAPSHOT_DAYS - 1)).isoformat()
        outside = (today_date - dt.timedelta(days=agentcat.PROJECT_DAILY_SNAPSHOT_DAYS)).isoformat()
        agentcat.write_json_atomic(
            agentcat.project_daily_file(),
            {inside: {"repo": 3}, outside: {"repo": 4}},
        )

        snapshot_slice = agentcat.update_project_daily({})

        self.assertEqual(snapshot_slice, {inside: {"repo": 3}})
        ledger = json.loads(agentcat.project_daily_file().read_text(encoding="utf-8"))
        self.assertEqual(ledger, {inside: {"repo": 3}, outside: {"repo": 4}})

    def test_build_snapshot_exposes_projects_daily_and_capability(self) -> None:
        snapshot = agentcat.build_snapshot()

        self.assertIn("projects.daily", snapshot["capabilities"])
        self.assertIsInstance(snapshot.get("projectsDaily"), dict)

    def test_gemini_snapshot_reads_otel_token_metrics(self) -> None:
        agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        start_time = [int(now.timestamp()), 0]
        next_start_time = [int(now.timestamp()) + 1, 0]

        def point(token_type: str, value: int, start: list[int]) -> dict:
            return {
                "attributes": {
                    "model": "gemini-test",
                    "session.id": "session-a",
                    "type": token_type,
                },
                "startTime": start,
                "endTime": "[Circular]",
                "value": {"sum": value},
            }

        payload = {
            "scopeMetrics": [
                {
                    "metrics": [
                        {
                            "descriptor": {"name": "gemini_cli.token.usage"},
                            "dataPoints": [
                                point("input", 100, start_time),
                                point("input", 125, start_time),
                                point("output", 20, next_start_time),
                                point("cache", 300, next_start_time),
                                point("thought", 5, next_start_time),
                                point("tool", 0, next_start_time),
                            ],
                        }
                    ]
                }
            ]
        }

        # Gemini CLI writes pretty-printed OpenTelemetry objects back-to-back,
        # not newline-delimited JSON.
        agentcat.GEMINI_TELEMETRY.write_text(
            json.dumps({"resourceMetrics": []}, indent=2) + "\n" + json.dumps(payload, indent=2),
            encoding="utf-8",
        )

        snapshot = agentcat.gemini_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 5)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 125)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 20)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 300)
        self.assertEqual(snapshot["tokens"]["thoughtTokens"], 5)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 450)
        self.assertEqual(snapshot["tokens"]["today"], 450)
        self.assertEqual(snapshot["tokens"]["week"], 450)
        self.assertEqual(snapshot["tokens"]["month"], 450)
        self.assertEqual(snapshot["tokens"]["all"], 450)
        self.assertEqual(snapshot["models"]["gemini-test"]["inputTokens"], 125)
        self.assertEqual(snapshot["models"]["gemini-test"]["today"], 450)
        self.assertEqual(snapshot["models"]["gemini-test"]["week"], 450)
        self.assertEqual(snapshot["models"]["gemini-test"]["month"], 450)
        self.assertEqual(snapshot["models"]["gemini-test"]["all"], 450)

    def test_gemini_snapshot_merges_antigravity_cli_telemetry(self) -> None:
        agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)

        def payload(session: str, model: str, token_type: str, value: int) -> dict:
            return {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "descriptor": {"name": "gemini_cli.token.usage"},
                                "dataPoints": [
                                    {
                                        "attributes": {
                                            "model": model,
                                            "session.id": session,
                                            "type": token_type,
                                        },
                                        "startTime": [int(now.timestamp()), 0],
                                        "endTime": "[Circular]",
                                        "value": {"sum": value},
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }

        agentcat.GEMINI_TELEMETRY.write_text(
            json.dumps(payload("gemini-session", "gemini-test", "input", 100)),
            encoding="utf-8",
        )
        agentcat.ANTIGRAVITY_TELEMETRY.write_text(
            json.dumps(payload("antigravity-session", "gemini-test", "output", 50)),
            encoding="utf-8",
        )

        snapshot = agentcat.gemini_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["canonicalProvider"], "google")
        self.assertEqual(snapshot["events"], 2)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 100)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 50)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 150)
        self.assertEqual(snapshot["models"]["gemini-test"]["all"], 150)
        self.assertEqual(snapshot["cache"]["source"], "multi-source-full-log-index")
        self.assertEqual(snapshot["sources"]["geminiCli"]["tokens"], 100)
        self.assertEqual(snapshot["sources"]["antigravityCli"]["tokens"], 50)
        self.assertTrue(agentcat.GEMINI_USAGE_CACHE.exists())
        self.assertTrue(agentcat.ANTIGRAVITY_USAGE_CACHE.exists())

    def test_split_google_cli_snapshots_does_not_borrow_gemini_tokens_for_antigravity(self) -> None:
        # Antigravity bills server-side and never writes a local telemetry outfile,
        # so it must stay a SEPARATE provider with empty tokens — Gemini-CLI usage
        # is never inferred onto it, even when Antigravity history/activity exists.
        agentcat.ANTIGRAVITY_CLI_DIR.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc)
        today = agentcat.day_key_for_timestamp(now)
        yesterday = agentcat.day_key_for_timestamp(now - dt.timedelta(days=1))
        (agentcat.ANTIGRAVITY_CLI_DIR / "history.jsonl").write_text(
            json.dumps({"timestamp": int(now.timestamp() * 1000), "conversationId": "agy-conv"}) + "\n",
            encoding="utf-8",
        )
        common_usage = {
            "tokens": {"inputTokens": 210, "outputTokens": 90, "totalTokens": 300, "all": 300},
            "models": {"gemini-test": {"inputTokens": 210, "outputTokens": 90, "all": 300}},
            "dailyTokens": {yesterday: 100, today: 200},
            "hourlyTokens": {f"{yesterday}T12": 100, f"{today}T12": 200},
            "modelDailyTokens": {"gemini-test": {yesterday: 100, today: 200}},
            "events": 12,
            "cache": {"source": "full-log-index"},
        }
        gemini = {
            "status": "ok",
            "source": str(agentcat.GEMINI_TELEMETRY),
            "canonicalProvider": "google",
            "providerLabel": "Gemini",
            "displayName": "Gemini",
            "sources": {
                "geminiCli": {"installed": True, "status": "ok", "tokens": 300},
                "antigravityCli": {
                    "installed": True,
                    "status": "no_telemetry_yet",
                    "source": str(agentcat.ANTIGRAVITY_TELEMETRY),
                    "tokens": 0,
                },
            },
            "_sourceUsages": {"geminiCli": common_usage},
            "tokens": common_usage["tokens"],
            "models": {},
            "dailyTokens": common_usage["dailyTokens"],
            "hourlyTokens": common_usage["hourlyTokens"],
            "events": 12,
            "cache": {"source": "full-log-index"},
            "breakdown": agentcat.empty_breakdown(),
        }

        gemini_provider, antigravity_provider = agentcat.split_google_cli_snapshots(
            gemini,
            {"countsByProvider": {"gemini": 0, "antigravity": 1}},
        )

        # Gemini keeps the full, real usage — no day was split off to Antigravity.
        self.assertEqual(gemini_provider["tokens"]["totalTokens"], 300)
        self.assertEqual(gemini_provider["tokens"]["inputTokens"], 210)
        self.assertEqual(gemini_provider["tokens"]["outputTokens"], 90)
        self.assertEqual(gemini_provider["dailyTokens"], {yesterday: 100, today: 200})

        # Antigravity is its own provider, but empty and honest — no Gemini tokens.
        self.assertEqual(antigravity_provider["providerLabel"], "Antigravity")
        self.assertEqual(antigravity_provider["displayName"], "Antigravity")
        self.assertEqual(antigravity_provider["canonicalProvider"], "google")
        self.assertEqual(antigravity_provider["status"], "no_telemetry_yet")
        self.assertEqual(antigravity_provider["tokens"], {})
        self.assertEqual(antigravity_provider["models"], {})
        self.assertEqual(antigravity_provider["dailyTokens"], {})
        self.assertEqual(antigravity_provider["events"], 0)
        self.assertNotEqual(antigravity_provider["sourceAttribution"], "inferred-from-gemini-telemetry")

    def test_antigravity_gen_metadata_parser_is_defensive(self) -> None:
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        parsed = agentcat._antigravity_gen_metrics(_antigravity_fixture_blob(timestamp=now))

        self.assertIsNotNone(parsed)
        model, when, metrics = parsed
        self.assertEqual(model, "gemini-3-pro-high")
        self.assertEqual(int(when.timestamp()), now)
        self.assertEqual(
            metrics,
            {
                "inputTokens": 100,
                "outputTokens": 30,
                "cacheReadInputTokens": 7,
                "thoughtTokens": 5,
            },
        )
        self.assertIsNone(agentcat._antigravity_gen_metrics(b"\x0a\xff"))
        self.assertIsNone(
            agentcat._antigravity_gen_metrics(
                _antigravity_fixture_blob(
                    timestamp=now,
                    input_tokens=agentcat._ANTIGRAVITY_TOKEN_SANITY_MAX,
                )
            )
        )

    def test_antigravity_sqlite_usage_reads_real_generation_rows(self) -> None:
        conversations = agentcat.antigravity_conversations_dir()
        conversations.mkdir(parents=True)
        database = conversations / "conversation.db"
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("create table gen_metadata (data blob)")
            connection.execute(
                "insert into gen_metadata(data) values (?)",
                (_antigravity_fixture_blob(timestamp=int(now.timestamp())),),
            )
            connection.execute("insert into gen_metadata(data) values (?)", (b"schema-drift",))
            connection.commit()

        usage = agentcat.antigravity_sqlite_usage()

        self.assertIsNotNone(usage)
        self.assertEqual(usage["status"], "ok")
        self.assertEqual(usage["events"], 1)
        self.assertEqual(usage["tokens"]["totalTokens"], 142)
        self.assertEqual(usage["tokens"]["inputTokens"], 100)
        self.assertEqual(usage["dailyTokens"][agentcat.day_key_for_timestamp(now)], 142)
        self.assertEqual(usage["models"]["gemini-3-pro-high"]["totalTokens"], 142)

    def test_split_google_cli_snapshots_prefers_antigravity_sqlite(self) -> None:
        conversations = agentcat.antigravity_conversations_dir()
        conversations.mkdir(parents=True)
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        with closing(sqlite3.connect(conversations / "conversation.db")) as connection:
            connection.execute("create table gen_metadata (data blob)")
            connection.execute(
                "insert into gen_metadata(data) values (?)",
                (_antigravity_fixture_blob(timestamp=int(now.timestamp())),),
            )
            connection.commit()
        common_usage = {
            "tokens": {"inputTokens": 210, "outputTokens": 90, "totalTokens": 300, "all": 300},
            "models": {},
            "dailyTokens": {agentcat.day_key_for_timestamp(now): 300},
            "hourlyTokens": {},
            "events": 2,
            "cache": {"source": "full-log-index"},
        }
        gemini = {
            "status": "ok",
            "sources": {
                "geminiCli": {"source": "gemini-telemetry", "installed": True},
                "antigravityCli": {"installed": True},
            },
            "_sourceUsages": {"geminiCli": common_usage},
            "tokens": common_usage["tokens"],
            "models": {},
            "dailyTokens": common_usage["dailyTokens"],
            "hourlyTokens": {},
            "events": 2,
            "cache": {"source": "full-log-index"},
            "breakdown": agentcat.empty_breakdown(),
        }

        gemini_provider, antigravity_provider = agentcat.split_google_cli_snapshots(gemini, None)

        self.assertEqual(gemini_provider["tokens"]["totalTokens"], 300)
        self.assertEqual(gemini_provider["sources"], {"geminiCli": {"source": "gemini-telemetry", "installed": True}})
        self.assertEqual(antigravity_provider["tokens"]["totalTokens"], 142)
        self.assertEqual(antigravity_provider["sourceAttribution"], "local-sqlite-trajectory")
        self.assertEqual(
            antigravity_provider["sources"]["antigravityCli"]["collectionMethod"],
            "local_sqlite_trajectory",
        )

    def _antigravity_wal_database(self, target: Path, timestamps: List[int]) -> None:
        """Place a WAL-mode DB whose rows live only in an un-checkpointed -wal,
        with no -shm: what Antigravity leaves behind after it exits mid-WAL."""
        staging = self.root / "staging"
        staging.mkdir(exist_ok=True)
        source = staging / target.name
        writer = sqlite3.connect(source)
        try:
            writer.execute("pragma journal_mode=wal")
            writer.execute("pragma wal_autocheckpoint=0")
            writer.execute("create table gen_metadata (data blob)")
            for timestamp in timestamps:
                writer.execute(
                    "insert into gen_metadata(data) values (?)",
                    (_antigravity_fixture_blob(timestamp=timestamp),),
                )
            writer.commit()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            target.with_name(target.name + "-wal").write_bytes(
                source.with_name(source.name + "-wal").read_bytes()
            )
        finally:
            writer.close()

    def test_antigravity_reads_wal_db_without_shm_and_never_writes_beside_it(self) -> None:
        # releases#44 items 3+4: the app's new folder, a WAL DB with no -shm.
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        conversations = agentcat.ANTIGRAVITY_APP_DIR / "conversations"
        database = conversations / "94d815b6.db"
        self._antigravity_wal_database(database, [now, now])
        before = {path.name: path.read_bytes() for path in conversations.iterdir()}
        self.assertEqual(sorted(before), ["94d815b6.db", "94d815b6.db-wal"])

        usage = agentcat.antigravity_sqlite_usage()

        self.assertIsNotNone(usage)
        self.assertEqual(usage["events"], 2)
        self.assertEqual(usage["tokens"]["totalTokens"], 284)
        after = {path.name: path.read_bytes() for path in conversations.iterdir()}
        self.assertEqual(after, before)  # no -shm created, nothing rewritten

    def test_antigravity_clean_wal_db_is_read_in_place_without_side_files(self) -> None:
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        conversations = agentcat.ANTIGRAVITY_APP_DIR / "conversations"
        conversations.mkdir(parents=True)
        database = conversations / "c768066c.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("pragma journal_mode=wal")
            connection.execute("create table gen_metadata (data blob)")
            connection.execute(
                "insert into gen_metadata(data) values (?)",
                (_antigravity_fixture_blob(timestamp=now),),
            )
            connection.commit()
        for suffix in ("-wal", "-shm"):
            side = database.with_name(database.name + suffix)
            if side.exists():
                side.unlink()
        before = {path.name: path.read_bytes() for path in conversations.iterdir()}

        with patch.object(agentcat.shutil, "copyfile", side_effect=AssertionError("no copy needed")):
            usage = agentcat.antigravity_sqlite_usage()

        self.assertEqual(usage["tokens"]["totalTokens"], 142)
        self.assertEqual({path.name: path.read_bytes() for path in conversations.iterdir()}, before)

    def _recording_connect(self, uris: List[str]):
        real_connect = agentcat.sqlite3.connect

        def connect(target, *args, **kwargs):
            uris.append(str(target))
            return real_connect(target, *args, **kwargs)

        return patch.object(agentcat.sqlite3, "connect", side_effect=connect)

    def test_antigravity_running_app_with_empty_wal_is_not_read_immutable(self) -> None:
        # While Antigravity runs, a checkpoint can leave a 0-byte -wal next to
        # its -shm. immutable=1 would skip the writer's locks; use mode=ro.
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        conversations = agentcat.ANTIGRAVITY_APP_DIR / "conversations"
        conversations.mkdir(parents=True)
        database = conversations / "live.db"
        writer = sqlite3.connect(database)
        try:
            writer.execute("pragma journal_mode=wal")
            writer.execute("create table gen_metadata (data blob)")
            writer.execute("insert into gen_metadata(data) values (?)", (_antigravity_fixture_blob(timestamp=now),))
            writer.commit()
            writer.execute("pragma wal_checkpoint(TRUNCATE)")
            self.assertEqual(database.with_name("live.db-wal").stat().st_size, 0)
            self.assertTrue(database.with_name("live.db-shm").exists())
            uris: List[str] = []
            with self._recording_connect(uris):
                rows = agentcat.antigravity_read_gen_rows(database)
        finally:
            writer.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(uris), 1)
        self.assertIn("mode=ro", uris[0])
        self.assertNotIn("immutable", uris[0])

    def test_antigravity_side_file_combinations_pick_the_safe_reader(self) -> None:
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        conversations = agentcat.ANTIGRAVITY_APP_DIR / "conversations"
        conversations.mkdir(parents=True)
        database = conversations / "c.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("create table gen_metadata (data blob)")
            connection.execute("insert into gen_metadata(data) values (?)", (_antigravity_fixture_blob(timestamp=now),))
            connection.commit()
        wal = database.with_name("c.db-wal")
        shm = database.with_name("c.db-shm")

        uris: List[str] = []
        with self._recording_connect(uris):
            agentcat.antigravity_read_gen_rows(database)
        self.assertEqual(len(uris), 1)
        self.assertIn("immutable=1", uris[0])  # neither side file

        for present in ((wal,), (shm,)):
            for side in (wal, shm):
                if side.exists():
                    side.unlink()
            for side in present:
                side.write_bytes(b"")
            uris.clear()
            with self._recording_connect(uris):
                rows = agentcat.antigravity_read_gen_rows(database)
            # Only one side file: never in place, always the private copy.
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(uris), 1, present)
            self.assertNotIn(str(conversations), uris[0])

    def test_antigravity_scans_both_conversation_folders_once_each(self) -> None:
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        legacy = agentcat.ANTIGRAVITY_CLI_DIR / "conversations"
        current = agentcat.ANTIGRAVITY_APP_DIR / "conversations"
        for folder, name, count in ((legacy, "old.db", 1), (current, "new.db", 2), (legacy, "both.db", 1), (current, "both.db", 3)):
            folder.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(folder / name)) as connection:
                connection.execute("create table gen_metadata (data blob)")
                for _ in range(count):
                    connection.execute(
                        "insert into gen_metadata(data) values (?)",
                        (_antigravity_fixture_blob(timestamp=now),),
                    )
                connection.commit()
        stale = legacy / "both.db"
        os.utime(stale, (now - 3600, now - 3600))

        reads: List[str] = []
        real_read = agentcat.antigravity_read_gen_rows

        def counting_read(database):
            reads.append(str(database))
            return real_read(database)

        with patch.object(agentcat, "antigravity_read_gen_rows", side_effect=counting_read):
            usage = agentcat.antigravity_sqlite_usage()
            # A conversation id in both folders counts once (the newer copy).
            self.assertEqual(usage["events"], 1 + 2 + 3)
            self.assertNotIn(str(stale), reads)
            self.assertEqual(agentcat.antigravity_conversations_dir(), current)
            # Unchanged databases are not opened again on the next tick.
            reads.clear()
            self.assertEqual(agentcat.antigravity_sqlite_usage()["events"], 6)
            self.assertEqual(reads, [])

    def test_antigravity_reads_the_app_login_when_agy_has_none(self) -> None:
        # releases#44 item 5: the desktop app stores its login as
        # ~/.gemini/jetski-standalone-oauth-token, same nested shape.
        app_token = agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN
        app_token.parent.mkdir(parents=True, exist_ok=True)
        payload = {"auth_method": "consumer", "token": {
            "access_token": "app-access", "refresh_token": "app-refresh",
            "token_type": "Bearer", "expiry": "2026-09-06T17:23:00+09:00",
        }}
        app_token.write_text(json.dumps(payload), encoding="utf-8")
        before = app_token.read_bytes()

        creds = agentcat.read_antigravity_oauth_credentials()
        self.assertEqual(creds["access_token"], "app-access")
        self.assertEqual(creds["refresh_token"], "app-refresh")
        self.assertEqual(app_token.read_bytes(), before)

        # agy's own token, when present, still wins.
        agentcat.ANTIGRAVITY_OAUTH_TOKEN.parent.mkdir(parents=True, exist_ok=True)
        agentcat.ANTIGRAVITY_OAUTH_TOKEN.write_text(
            json.dumps({"token": {"access_token": "agy-access", "refresh_token": "agy-refresh"}}),
            encoding="utf-8",
        )
        self.assertEqual(agentcat.read_antigravity_oauth_credentials()["access_token"], "agy-access")
        # Gemini's own reader still never picks up an Antigravity login.
        self.assertIsNone(agentcat.read_gemini_oauth_credentials())

    def test_gemini_snapshot_distributes_cumulative_counter_deltas_by_day(self) -> None:
        agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
        # Local noon, not UTC noon: the product buckets on the local calendar date,
        # so a UTC-noon fixture lands on the previous day when run 00:00-09:00 KST.
        today = dt.datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        yesterday = today - dt.timedelta(days=1)
        start_time = [int(yesterday.timestamp()), 0]

        def payload(value: int, end: dt.datetime) -> dict:
            return {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "descriptor": {"name": "gemini_cli.token.usage"},
                                "dataPoints": [
                                    {
                                        "attributes": {
                                            "model": "gemini-test",
                                            "session.id": "session-a",
                                            "type": "input",
                                        },
                                        "startTime": start_time,
                                        "endTime": [int(end.timestamp()), 0],
                                        "value": {"sum": value},
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }

        agentcat.GEMINI_TELEMETRY.write_text(
            json.dumps(payload(100, yesterday), indent=2)
            + "\n"
            + json.dumps(payload(150, today), indent=2),
            encoding="utf-8",
        )

        snapshot = agentcat.gemini_snapshot()
        today_key = agentcat.day_key_for_timestamp(today)
        yesterday_key = agentcat.day_key_for_timestamp(yesterday)

        self.assertEqual(snapshot["tokens"]["inputTokens"], 150)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 150)
        self.assertEqual(snapshot["dailyTokens"][yesterday_key], 100)
        self.assertEqual(snapshot["dailyTokens"][today_key], 50)
        self.assertEqual(snapshot["models"]["gemini-test"]["all"], 150)
        self.assertEqual(snapshot["events"], 2)

    def test_gemini_initial_cumulative_sample_uses_local_date_boundary(self) -> None:
        import os
        import time

        if not hasattr(time, "tzset"):
            self.skipTest("requires POSIX tzset")

        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Seoul"
        time.tzset()
        try:
            agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
            start = dt.datetime(2026, 6, 18, 14, 55, tzinfo=dt.timezone.utc)
            end = dt.datetime(2026, 6, 18, 15, 5, tzinfo=dt.timezone.utc)
            self.assertEqual(start.date(), end.date())
            self.assertNotEqual(start.astimezone().date(), end.astimezone().date())

            payload = {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "descriptor": {"name": "gemini_cli.token.usage"},
                                "dataPoints": [
                                    {
                                        "attributes": {
                                            "model": "gemini-test",
                                            "session.id": "session-local-midnight",
                                            "type": "input",
                                        },
                                        "startTime": [int(start.timestamp()), 0],
                                        "endTime": [int(end.timestamp()), 0],
                                        "value": {"sum": 77},
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }
            agentcat.GEMINI_TELEMETRY.write_text(json.dumps(payload), encoding="utf-8")

            snapshot = agentcat.gemini_snapshot()
            start_key = agentcat.day_key_for_timestamp(start)
            end_key = agentcat.day_key_for_timestamp(end)

            self.assertEqual(snapshot["dailyTokens"], {start_key: 77})
            self.assertNotIn(end_key, snapshot["dailyTokens"])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_gemini_snapshot_indexes_full_log_across_stream_chunks(self) -> None:
        agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
        # Local noon, not UTC noon: the product buckets on the local calendar date,
        # so a UTC-noon fixture lands on the previous day when run 00:00-09:00 KST.
        today = dt.datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        old_day = today - dt.timedelta(days=9)

        def payload(session: str, value: int, when: dt.datetime) -> dict:
            return {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "descriptor": {"name": "gemini_cli.token.usage"},
                                "dataPoints": [
                                    {
                                        "attributes": {
                                            "model": "gemini-test",
                                            "session.id": session,
                                            "type": "input",
                                        },
                                        "startTime": [int(when.timestamp()), 0],
                                        "endTime": "[Circular]",
                                        "value": value,
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }

        agentcat.GEMINI_TELEMETRY.write_text(
            json.dumps(payload("old", 90, old_day), indent=2)
            + "\n"
            + (" " * 512)
            + "\n"
            + json.dumps(payload("today", 10, today), indent=2)
            + "\n",
            encoding="utf-8",
        )

        with patch.object(agentcat, "GEMINI_TELEMETRY_STREAM_CHUNK_BYTES", 128):
            snapshot = agentcat.gemini_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["tokens"]["all"], 100)
        self.assertEqual(snapshot["tokens"]["today"], 10)
        self.assertEqual(snapshot["dailyTokens"][agentcat.day_key_for_timestamp(old_day)], 90)
        self.assertEqual(snapshot["dailyTokens"][agentcat.day_key_for_timestamp(today)], 10)
        self.assertEqual(snapshot["cache"]["source"], "full-log-index")
        self.assertTrue(agentcat.GEMINI_USAGE_CACHE.exists())
        cached = json.loads(agentcat.GEMINI_USAGE_CACHE.read_text(encoding="utf-8"))
        self.assertEqual(cached["offset"], agentcat.GEMINI_TELEMETRY.stat().st_size)

    def test_gemini_usage_cache_clamps_overlarge_offset_for_same_file_size(self) -> None:
        agentcat.GEMINI_TELEMETRY.parent.mkdir(parents=True)
        agentcat.GEMINI_TELEMETRY.write_text("{}\n", encoding="utf-8")
        stat = agentcat.GEMINI_TELEMETRY.stat()
        agentcat.GEMINI_USAGE_CACHE.write_text(
            json.dumps(
                {
                    "version": agentcat.GEMINI_USAGE_CACHE_VERSION,
                    "source": str(agentcat.GEMINI_TELEMETRY),
                    "offset": stat.st_size + 100,
                    "size": stat.st_size,
                    "tokenClasses": {"inputTokens": 1},
                }
            ),
            encoding="utf-8",
        )

        state = agentcat.load_gemini_usage_state(stat)

        self.assertEqual(state["offset"], stat.st_size)
        self.assertEqual(state["tokenClasses"]["inputTokens"], 1)

    def test_kimi_snapshot_reads_kimi_code_logs_without_prompt_files(self) -> None:
        log_dir = (
            agentcat.HOME
            / ".kimi-code"
            / "sessions"
            / "wd_repo_abc"
            / "session_123"
            / "logs"
        )
        log_dir.mkdir(parents=True)
        (log_dir / "kimi-code.log").write_text(
            "\n".join(
                [
                    "2026-07-17T12:28:31.021Z INFO  llm config  turnStep=0.1 provider=kimi model=k3 modelAlias=kimi-code/k3 thinkingEffort=max systemPromptChars=29817 toolCount=25",
                    "2026-07-17T12:28:54.138Z INFO  llm response  turnStep=0/1 ttftMs=3945 outputTokens=448",
                    "2026-07-17T12:29:03.274Z INFO  llm response  turnStep=0/2 ttftMs=3952 outputTokens=174",
                ]
            ),
            encoding="utf-8",
        )
        history_dir = agentcat.HOME / ".kimi-code" / "user-history"
        history_dir.mkdir(parents=True)
        (history_dir / "prompt.jsonl").write_text('{"content":"must not be parsed"}\n', encoding="utf-8")

        snapshot = agentcat.kimi_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 2)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 622)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 622)
        self.assertEqual(snapshot["models"]["kimi-code/k3"]["outputTokens"], 622)
        self.assertEqual(snapshot["sources"]["kimiCodeLogFiles"], 1)

    def test_kimi_snapshot_reads_legacy_wire_logs(self) -> None:
        root = agentcat.HOME / ".kimi"
        session_dir = root / "sessions" / "group" / "session"
        session_dir.mkdir(parents=True)
        (root / "config.json").write_text('{"model":"kimi-for-coding"}', encoding="utf-8")
        (session_dir / "wire.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"message": {"type": "metadata", "payload": {"token_usage": {"total": 999}}}}),
                    json.dumps(
                        {
                            "timestamp": 1770983427.123,
                            "message": {
                                "type": "StatusUpdate",
                                "payload": {
                                    "token_usage": {
                                        "input_other": 100,
                                        "output": 50,
                                        "input_cache_read": 10,
                                        "input_cache_creation": 20,
                                        "total": 180,
                                    }
                                },
                            },
                        }
                    ),
                ]
            ),
            encoding="utf-8",
        )

        snapshot = agentcat.kimi_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 1)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 100)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 50)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 10)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 20)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 180)
        self.assertEqual(snapshot["sources"]["wireLogFiles"], 1)

    def test_kimi_snapshot_reads_modern_agent_wire_logs_without_legacy_double_count(self) -> None:
        root = agentcat.HOME / ".kimi-code"
        session_dir = root / "sessions" / "wd_repo_abc" / "session_123"
        (root / "config.json").parent.mkdir(parents=True)
        (root / "config.json").write_text('{"model":"kimi-code/k3"}', encoding="utf-8")

        def write_wire(agent: str, usage: dict) -> None:
            wire = session_dir / "agents" / agent / "wire.jsonl"
            wire.parent.mkdir(parents=True)
            wire.write_text(
                json.dumps(
                    {
                        "type": "usage.record",
                        "time": 1770983427123,
                        "usageScope": "turn",
                        "usage": usage,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

        write_wire(
            "main",
            {
                "inputOther": 100,
                "output": 50,
                "inputCacheRead": 10,
                "inputCacheCreation": 20,
            },
        )
        write_wire(
            "agent-1",
            {
                "inputOther": 40,
                "output": 30,
                "inputCacheRead": 5,
                "inputCacheCreation": 5,
            },
        )
        code_log = session_dir / "logs" / "kimi-code.log"
        code_log.parent.mkdir(parents=True)
        code_log.write_text(
            "2026-07-17T12:28:54.138Z INFO llm response turnStep=0/1 outputTokens=500\n",
            encoding="utf-8",
        )
        (session_dir / "wire.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": 1770983427.123,
                    "message": {
                        "type": "StatusUpdate",
                        "payload": {"token_usage": {"input_other": 999, "total": 999}},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        snapshot = agentcat.kimi_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 2)
        self.assertEqual(snapshot["sessions"], 1)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 140)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 80)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 15)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 25)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 260)
        self.assertEqual(snapshot["sources"]["kimiCodeLogFiles"], 0)
        self.assertEqual(snapshot["sources"]["wireLogFiles"], 2)

    def test_grok_snapshot_reports_local_hook_without_claiming_tokens(self) -> None:
        hook_dir = agentcat.HOME / ".grok" / "hooks"
        hook_dir.mkdir(parents=True)
        (hook_dir / "orca-status.json").write_text('{"hooks":{}}', encoding="utf-8")

        snapshot = agentcat.grok_snapshot()

        self.assertEqual(snapshot["status"], "no_token_events_yet")
        self.assertEqual(snapshot["events"], 0)
        self.assertEqual(snapshot["tokens"]["all"], 0)
        self.assertEqual(snapshot["sources"]["hookFiles"], 1)

    def _write_grok_updates(self, cwd: str, session_id: str, lines: List[str]) -> Path:
        encoded = urllib.parse.quote(cwd, safe="")
        session_dir = agentcat.HOME / ".grok" / "sessions" / encoded / session_id
        session_dir.mkdir(parents=True)
        path = session_dir / "updates.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_grok_snapshot_reads_session_usage_and_media(self) -> None:
        self._write_grok_updates(
            "/Users/me/project",
            "session-a",
            [
                json.dumps({
                    "params": {
                        "_meta": {"agentTimestampMs": 1_780_000_000_000, "promptId": "p1"},
                        "update": {
                            "sessionUpdate": "turn_completed",
                            "prompt_id": "p1",
                            "usage": {
                                "inputTokens": 100,
                                "outputTokens": 20,
                                "cachedReadTokens": 10,
                                "cacheCreationTokens": 5,
                                "reasoningTokens": 7,
                                "totalTokens": 142,
                                "modelUsage": {"grok-4.5-build": {"totalTokens": 142}},
                            },
                        },
                    }
                }),
                json.dumps({
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "img-1",
                            "title": "must not be parsed as usage",
                            "_meta": {"x.ai/tool": {"name": "image_gen", "kind": "generate"}},
                        }
                    }
                }),
                json.dumps({
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "img-1",
                            "_meta": {"x.ai/tool.name": "image_gen"},
                        }
                    }
                }),
                json.dumps({
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "vid-1",
                            "_meta": {"x.ai/tool.name": "image_to_video"},
                        }
                    }
                }),
                json.dumps({"role": "user", "content": "secret prompt must be ignored"}),
            ],
        )

        snapshot = agentcat.grok_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 1)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 100)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 20)
        self.assertEqual(snapshot["tokens"]["cacheReadInputTokens"], 10)
        self.assertEqual(snapshot["tokens"]["cacheCreationInputTokens"], 5)
        self.assertEqual(snapshot["tokens"]["reasoningTokens"], 7)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 142)
        self.assertEqual(snapshot["models"]["grok-4.5-build"]["totalTokens"], 142)
        self.assertEqual(snapshot["media"]["images"], 1)
        self.assertEqual(snapshot["media"]["videos"], 1)
        self.assertEqual(snapshot["projects"]["items"][0]["name"], "project")
        self.assertEqual(snapshot["projects"]["items"][0]["tokens"], 142)
        self.assertEqual(snapshot["breakdown"]["status"], "ok")

    def test_grok_snapshot_dedupes_prompt_usage(self) -> None:
        self._write_grok_updates(
            "/tmp/app",
            "session-b",
            [
                json.dumps({
                    "params": {
                        "update": {
                            "sessionUpdate": "turn_completed",
                            "prompt_id": "same",
                            "usage": {"inputTokens": 50, "outputTokens": 5, "totalTokens": 55},
                        }
                    }
                }),
                json.dumps({
                    "params": {
                        "update": {
                            "sessionUpdate": "turn_completed",
                            "prompt_id": "same",
                            "usage": {"inputTokens": 80, "outputTokens": 9, "totalTokens": 89},
                        }
                    }
                }),
            ],
        )

        snapshot = agentcat.grok_snapshot()

        self.assertEqual(snapshot["events"], 1)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 89)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 80)

    def test_grok_limits_from_credits_weekly_window(self) -> None:
        limits = agentcat.grok_limits_from_billing_response(
            {
                "config": {
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "start": "2026-08-11T06:32:59.329225+00:00",
                        "end": "2026-08-18T06:32:59.329225+00:00",
                    },
                    "creditUsagePercent": 94.0,
                    "productUsage": [
                        {"product": "GrokBuild", "usagePercent": 79.0},
                        {"product": "GrokImagine", "usagePercent": 14.0},
                    ],
                    "billingPeriodEnd": "2026-08-18T06:32:59.329225+00:00",
                }
            }
        )
        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["planType"], "weekly")
        self.assertAlmostEqual(limits["weeklyUsedPercent"], 94.0)
        self.assertEqual(limits["weeklyResetAt"], agentcat.reset_epoch("2026-08-18T06:32:59.329225+00:00"))
        ids = [row["id"] for row in limits["quotas"]]
        self.assertEqual(ids[0], "grok:7d")
        self.assertIn("grok:build", ids)
        self.assertIn("grok:imagine", ids)
        weekly = next(row for row in limits["quotas"] if row["id"] == "grok:7d")
        self.assertEqual(weekly["label"], "7일")
        self.assertAlmostEqual(weekly["usedPercent"], 94.0)
        self.assertAlmostEqual(weekly["remainingPercent"], 6.0)

    def test_grok_limits_from_billing_unlimited_still_exposes_reset(self) -> None:
        limits = agentcat.grok_limits_from_billing_response(
            {
                "config": {
                    "monthlyLimit": {"val": 0},
                    "used": {"val": 219},
                    "billingPeriodStart": "2026-08-01T00:00:00+00:00",
                    "billingPeriodEnd": "2026-09-01T00:00:00+00:00",
                }
            }
        )
        self.assertEqual(limits["status"], "auto")
        self.assertIsNone(limits["monthlyTokens"])
        self.assertIsNone(limits["weeklyUsedPercent"])
        self.assertEqual(limits["weeklyResetAt"], 1788220800)
        self.assertEqual(limits["quotas"][0]["id"], "grok:monthly")
        self.assertEqual(limits["quotas"][0]["label"], "월별 초기화")
        self.assertEqual(limits["quotas"][0]["used"], 219)
        self.assertIsNone(limits["quotas"][0]["limit"])
        self.assertEqual(limits["quotas"][0]["resetAt"], 1788220800)

    def test_grok_limits_from_billing_with_cap(self) -> None:
        limits = agentcat.grok_limits_from_billing_response(
            {
                "config": {
                    "monthlyLimit": {"val": 1000},
                    "used": {"val": 250},
                    "billingPeriodEnd": "2026-09-01T00:00:00+00:00",
                }
            }
        )
        self.assertEqual(limits["monthlyTokens"], 1000)
        self.assertEqual(limits["weeklyUsedPercent"], 25.0)
        self.assertEqual(limits["quotas"][0]["remaining"], 750)
        self.assertEqual(limits["quotas"][0]["usedPercent"], 25.0)
        self.assertEqual(limits["quotas"][0]["label"], "월별 한도")
        self.assertEqual(limits["weeklyResetAt"], 1788220800)

    def test_grok_live_limits_token_missing(self) -> None:
        limits = agentcat.grok_live_limits(force=True)
        self.assertEqual(limits.get("reason"), "token_missing")

    def test_kimi_limits_from_usages_maps_windows_and_reset(self) -> None:
        limits = agentcat.kimi_limits_from_usage_response(
            {
                "usage": {
                    "limit": "100",
                    "used": "7",
                    "remaining": "93",
                    "resetTime": "2026-08-21T12:24:01.604251Z",
                },
                "limits": [
                    {
                        "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {
                            "limit": "100",
                            "remaining": "100",
                            "resetTime": "2026-08-16T12:24:01.604251Z",
                        },
                    }
                ],
            }
        )
        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["shortWindowMinutes"], 300)
        self.assertAlmostEqual(limits["weeklyUsedPercent"], 7.0, places=5)
        ids = [row["id"] for row in limits["quotas"]]
        self.assertIn("kimi:5h", ids)
        self.assertIn("kimi:7d", ids)
        weekly = next(row for row in limits["quotas"] if row["id"] == "kimi:7d")
        self.assertEqual(weekly["used"], 7)
        self.assertEqual(weekly["remaining"], 93)
        self.assertEqual(weekly["resetAt"], agentcat.reset_epoch("2026-08-21T12:24:01.604251Z"))

    def test_kimi_live_limits_token_missing(self) -> None:
        limits = agentcat.kimi_live_limits(force=True)
        self.assertEqual(limits.get("reason"), "token_missing")

    def test_classify_kimi_and_grok_cli_processes(self) -> None:
        self.assertEqual(agentcat.classify_process("kimi-code"), "kimi")
        self.assertEqual(agentcat.classify_process("/Users/me/.kimi-code/bin/kimi-code"), "kimi")
        self.assertEqual(agentcat.classify_process("grok --prompt hello"), "grok")
        self.assertEqual(agentcat.classify_process("grock --prompt hello"), "grok")

    def test_foreign_sqlite_readers_preserve_source_files_and_read_wal_rows(self) -> None:
        def files(folder):
            return {p.name: (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes())
                    for p in folder.iterdir()}

        for reader in ("hermes", "opencode", "codex", "cursor"):
            for wal_only in (False, True):
                with self.subTest(reader=reader, wal_only=wal_only):
                    # Spaces, percent signs and fragments must be URI-escaped.
                    folder = self.root / f"{reader} # % {wal_only}"
                    folder.mkdir()
                    database = folder / "state.db"
                    staging = self.root / f"staging-{reader}-{wal_only}.db"
                    writer = sqlite3.connect(staging if wal_only else database)
                    try:
                        writer.execute("pragma journal_mode=wal")
                        writer.execute("pragma wal_autocheckpoint=0")
                        if reader == "hermes":
                            writer.execute("create table sessions (model text, input_tokens integer)")
                            writer.execute("insert into sessions values ('test-model', 123)")
                        elif reader == "opencode":
                            writer.execute("create table session (id text, time_archived integer, parent_id text)")
                            writer.execute("create table message (session_id text, time_created integer, data text)")
                            writer.execute("insert into message values (null, ?, ?)", (
                                int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
                                json.dumps({"role": "assistant", "modelID": "test-model", "tokens": {"input": 123}}),
                            ))
                        elif reader == "codex":
                            writer.execute("create table threads (tokens_used integer, model text)")
                            writer.execute("insert into threads values (123, 'test-model')")
                        else:
                            writer.execute("create table blobs (data text)")
                            writer.execute("insert into blobs values (?)", (
                                json.dumps({"role": "assistant", "content": "fixture response"}),
                            ))
                        writer.commit()
                        if wal_only:
                            database.write_bytes(staging.read_bytes())
                            database.with_name(database.name + "-wal").write_bytes(
                                staging.with_name(staging.name + "-wal").read_bytes())
                    finally:
                        if not wal_only:
                            writer.execute("pragma wal_checkpoint(truncate)")
                        writer.close()
                    if not wal_only:
                        # Apple's Python SQLite keeps empty WAL/SHM files on
                        # close. Explicitly construct the clean/no-sidecars
                        # fixture; only these closed temporary DBs are touched.
                        database.with_name(database.name + "-wal").unlink(missing_ok=True)
                        database.with_name(database.name + "-shm").unlink(missing_ok=True)
                    self.assertFalse(database.with_name(database.name + "-shm").exists())
                    self.assertEqual(database.with_name(database.name + "-wal").exists(), wal_only)
                    if reader == "opencode":
                        database = database.rename(folder / "opencode.db")
                        if wal_only:
                            (folder / "state.db-wal").rename(folder / "opencode.db-wal")
                    before = files(folder)
                    if reader == "hermes":
                        with patch.dict(os.environ, {"HERMES_HOME": str(folder)}):
                            result = agentcat.hermes_snapshot()
                    elif reader == "opencode":
                        with patch.object(agentcat, "opencode_data_dir", return_value=folder):
                            result = agentcat.opencode_snapshot()
                    elif reader == "codex":
                        with patch.object(agentcat, "codex_state_sqlite_paths", return_value=[database]):
                            result = agentcat.codex_sqlite_snapshot()
                    else:
                        result = list(agentcat.reflect_read_cursor_turns(database))
                    self.assertEqual(files(folder), before)
                    if reader == "cursor":
                        self.assertEqual(len(result), 1)
                        self.assertEqual(result[0]["text"], "fixture response")
                    else:
                        self.assertEqual(result["status"], "ok")
                        self.assertEqual(result["tokens"]["all"], 123)

    def test_foreign_sqlite_discards_raced_immutable_read(self) -> None:
        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                database = self.root / f"race-{checkpoint}.db"
                with closing(sqlite3.connect(database)) as writer:
                    writer.execute("pragma journal_mode=wal")
                    writer.execute("create table fixture (value integer)")
                    writer.execute("insert into fixture values (1)")
                    writer.commit()
                    writer.execute("pragma wal_checkpoint(truncate)")
                # Enter the immutable branch on SQLite builds that retain
                # empty sidecars after close (including Apple's Python 3.9).
                database.with_name(database.name + "-wal").unlink(missing_ok=True)
                database.with_name(database.name + "-shm").unlink(missing_ok=True)
                writer = sqlite3.connect(database)
                calls = []

                def read(connection):
                    rows = connection.execute("select value from fixture order by value").fetchall()
                    calls.append(rows)
                    if len(calls) == 1:
                        writer.execute("insert into fixture values (2)")
                        writer.commit()
                        if checkpoint:
                            writer.close()
                    return rows

                try:
                    self.assertEqual(agentcat.read_foreign_sqlite(database, read), [(1,), (2,)])
                    self.assertEqual(calls, [[(1,)], [(1,), (2,)]])
                finally:
                    writer.close()

    def test_foreign_sqlite_retries_unstable_private_copies(self) -> None:
        for checkpoint in (False, True):
            for changes in (1, 3):
                with self.subTest(checkpoint=checkpoint, changes=changes):
                    database = self.root / f"copy-{checkpoint}-{changes}.db"
                    with closing(sqlite3.connect(database)) as writer:
                        writer.execute("pragma journal_mode=wal")
                        writer.execute("create table fixture (value integer)")
                        writer.execute("insert into fixture values (1)")
                        writer.commit()
                        copied_databases = []
                        real_copy = agentcat.shutil.copyfile
                        temp_roots = []

                        def copy(source, target):
                            self.assertFalse(str(source).endswith("-shm"))
                            result = real_copy(source, target)
                            temp_roots.append(Path(target).parent)
                            if Path(source).resolve() == database.resolve():
                                copied_databases.append(source)
                                if len(copied_databases) <= changes:
                                    writer.execute("insert into fixture values (?)", (len(copied_databases) + 1,))
                                    writer.commit()
                                    if checkpoint:
                                        writer.execute("pragma wal_checkpoint(truncate)")
                            return result

                        def read(connection):
                            location = connection.execute("pragma database_list").fetchone()[2]
                            if Path(location).resolve() == database.resolve():
                                raise sqlite3.OperationalError("unable to open database file")
                            return connection.execute("select value from fixture order by value").fetchall()

                        with patch.object(agentcat.shutil, "copyfile", side_effect=copy):
                            if changes == 3:
                                with self.assertRaisesRegex(sqlite3.OperationalError, "changed while copying"):
                                    agentcat.read_foreign_sqlite(database, read)
                            else:
                                self.assertEqual(agentcat.read_foreign_sqlite(database, read), [(1,), (2,)])
                        self.assertEqual(len(copied_databases), 3 if changes == 3 else 2)
                        self.assertTrue(all(not folder.exists() for folder in temp_roots))

    def test_foreign_sqlite_resolves_symlink_before_finding_wal(self) -> None:
        database = self.root / "target # % 한글.db"
        link = self.root / "linked.db"
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("pragma journal_mode=wal")
            writer.execute("create table fixture (value integer)")
            writer.execute("insert into fixture values (123)")
            writer.commit()
            try:
                link.symlink_to(database)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            self.assertFalse(link.with_name(link.name + "-wal").exists())
            self.assertEqual(agentcat.read_foreign_sqlite(link, lambda conn:
                conn.execute("select value from fixture").fetchall()), [(123,)])

    @unittest.skipUnless(os.name == "nt", "Windows extended-length paths")
    def test_foreign_sqlite_windows_extended_path(self) -> None:
        database = self.root / "extended # % 한글.db"
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("create table fixture (value integer)")
            writer.execute("insert into fixture values (123)")
            writer.commit()
        extended = Path("\\\\?\\" + str(database.resolve()))
        self.assertEqual(agentcat.read_foreign_sqlite(extended, lambda conn:
            conn.execute("select value from fixture").fetchall()), [(123,)])

    def test_foreign_sqlite_preserves_sidecars_after_owner_exits(self) -> None:
        staging = self.root / "owner.db"
        folder = self.root / "owner-gone"
        folder.mkdir()
        database = folder / "database.db"
        with closing(sqlite3.connect(staging)) as writer:
            writer.execute("pragma journal_mode=wal")
            writer.execute("create table fixture (value integer)")
            writer.execute("insert into fixture values (123)")
            writer.commit()
            for suffix in ("", "-wal", "-shm"):
                target = Path(str(database) + suffix)
                target.write_bytes(Path(str(staging) + suffix).read_bytes())
                os.utime(target, (1000000000, 1000000000))
        before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes())
                  for p in folder.iterdir()}
        for _ in range(2):
            self.assertEqual(agentcat.read_foreign_sqlite(database, lambda conn:
                conn.execute("select value from fixture").fetchall()), [(123,)])
            self.assertEqual({p.name: (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes())
                              for p in folder.iterdir()}, before)

    def test_foreign_sqlite_schema_errors_never_copy(self) -> None:
        for live_wal in (False, True):
            database = self.root / f"schema-{live_wal}.db"
            writer = sqlite3.connect(database)
            writer.execute("pragma journal_mode=wal")
            writer.execute("create table fixture (value integer)")
            writer.commit()
            if not live_wal:
                writer.close()
            try:
                for sql, message in (("select missing from fixture", "no such column"),
                                     ("select * from missing", "no such table"),
                                     ("select from fixture", "syntax error")):
                    with self.subTest(live_wal=live_wal, sql=sql), patch.object(
                            agentcat.shutil, "copyfile", side_effect=AssertionError("must not copy")):
                        with self.assertRaisesRegex(sqlite3.OperationalError, message):
                            agentcat.read_foreign_sqlite(database, lambda conn: conn.execute(sql).fetchall())
            finally:
                writer.close()

    def test_foreign_sqlite_copy_fallback_is_limited_to_recoverable_errors(self) -> None:
        database = self.root / "errors.db"
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("create table fixture (value integer)")
            writer.execute("insert into fixture values (123)")
            writer.commit()
        for message in ("database is locked", "disk I/O error", "database disk image is malformed",
                        "file is not a database", "attempt to write a readonly database", "interrupted"):
            with self.subTest(message=message):
                calls = []

                def read(connection):
                    calls.append(connection)
                    if len(calls) == 1:
                        raise sqlite3.OperationalError(message)
                    return connection.execute("select value from fixture").fetchall()

                if message == "interrupted":
                    with patch.object(agentcat.shutil, "copyfile", side_effect=AssertionError("must not copy")):
                        with self.assertRaisesRegex(sqlite3.OperationalError, message):
                            agentcat.read_foreign_sqlite(database, read)
                    self.assertEqual(len(calls), 1)
                else:
                    self.assertEqual(agentcat.read_foreign_sqlite(database, read), [(123,)])
                    self.assertEqual(len(calls), 2)

    def test_foreign_sqlite_sweep_removes_only_old_private_copies(self) -> None:
        temp_root = self.root / "temp-copies"
        temp_root.mkdir()
        for name in ("agentcat-sqlite-old", "agentcat-sqlite-fresh", "agentcat-sqlite-unknown", "unrelated"):
            folder = temp_root / name
            folder.mkdir()
            (folder / "database.db").write_bytes(b"fixture")
            if name.endswith("unknown"):
                (folder / "keep.txt").write_text("not a database copy")
            os.utime(folder, (1000, 1000) if not name.endswith("fresh") else (5000, 5000))
        with patch.object(agentcat.tempfile, "gettempdir", return_value=str(temp_root)), patch.object(
                agentcat.time, "time", return_value=5000):
            agentcat.sweep_foreign_sqlite_copies()
        self.assertEqual({p.name for p in temp_root.iterdir()},
                         {"agentcat-sqlite-fresh", "agentcat-sqlite-unknown", "unrelated"})

    def test_foreign_sqlite_retries_failed_read_on_private_copy(self) -> None:
        database = self.root / "retry.db"
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("create table fixture (value integer)")
            writer.execute("insert into fixture values (123)")
            writer.commit()
        calls = []

        def read(connection):
            calls.append(connection)
            if len(calls) == 1:
                raise sqlite3.OperationalError("unable to open database file")
            return connection.execute("select value from fixture").fetchall()

        self.assertEqual(agentcat.read_foreign_sqlite(database, read), [(123,)])
        self.assertEqual(len(calls), 2)
        for connection in calls:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("select 1")

    def test_hermes_snapshot_reads_sqlite_sessions_and_preserves_unknown_cost(self) -> None:
        hermes_home = self.root / "hermes-home"
        hermes_home.mkdir(parents=True)
        db_path = hermes_home / "state.db"
        now_s = dt.datetime.now(dt.timezone.utc).timestamp()
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE sessions (
                  id TEXT PRIMARY KEY, model TEXT, started_at REAL,
                  input_tokens INTEGER, output_tokens INTEGER,
                  cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                  reasoning_tokens INTEGER, estimated_cost_usd REAL,
                  actual_cost_usd REAL
                )
                """
            )
            conn.executemany(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("trusted", "claude-sonnet-4-6", now_s, 1200, 300, 50, 20, 10, 0.12, 0.34),
                    ("skip", "claude-sonnet-4-6", now_s, 0, 0, 0, 0, 0, 0, 0),
                    ("included", "claude-sonnet-4-6", now_s, 10, 0, 0, 0, 0, 0, 0),
                    ("unknown", "model-without-pricing", now_s, 25, 5, 0, 0, 0, 0, 0),
                ],
            )
            conn.commit()

        missing_home = self.root / "missing-hermes-home"
        alias_home = self.root / "hermes-alias"
        alias_home.symlink_to(hermes_home, target_is_directory=True)
        with patch.dict(agentcat.os.environ, {"HERMES_HOME": f"{missing_home},{hermes_home},{alias_home}"}):
            snapshot = agentcat.hermes_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 3)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 1235)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 305)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 1620)
        self.assertAlmostEqual(snapshot["actualCostUsd"], 0.34)
        self.assertAlmostEqual(snapshot["costUsd"], 0.34)
        self.assertNotIn("costUsd", snapshot["models"]["model-without-pricing"])

    def test_hermes_snapshot_missing_db_is_not_found(self) -> None:
        missing_home = self.root / "missing-hermes-home"
        with patch.dict(agentcat.os.environ, {"HERMES_HOME": str(missing_home)}):
            snapshot = agentcat.hermes_snapshot()
        self.assertEqual(snapshot["status"], "not_found")
        self.assertEqual(snapshot["events"], 0)
        self.assertEqual(snapshot["tokens"].get("totalTokens", 0), 0)

    def test_hermes_snapshot_accepts_reduced_sessions_schema(self) -> None:
        hermes_home = self.root / "reduced-hermes-home"
        hermes_home.mkdir(parents=True)
        with closing(sqlite3.connect(hermes_home / "state.db")) as conn:
            conn.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, input_tokens INTEGER, output_tokens INTEGER)"
            )
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                ("reduced", "model-without-pricing", 40, 5),
            )
            conn.commit()

        with patch.dict(agentcat.os.environ, {"HERMES_HOME": str(hermes_home)}):
            snapshot = agentcat.hermes_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 1)
        self.assertEqual(snapshot["tokens"]["inputTokens"], 40)
        self.assertEqual(snapshot["tokens"]["outputTokens"], 5)
        self.assertNotIn("costUsd", snapshot)

    def test_opencode_snapshot_reads_sqlite_message_tokens(self) -> None:
        data_home = agentcat.HOME / ".local" / "share"
        opencode_dir = data_home / "opencode"
        opencode_dir.mkdir(parents=True)
        db_path = opencode_dir / "opencode.db"
        now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                create table session (
                  id text primary key,
                  parent_id text,
                  directory text,
                  title text,
                  time_archived integer
                )
                """
            )
            conn.execute(
                "create table message (id text primary key, session_id text, time_created integer, data text)"
            )
            conn.execute(
                "insert into session(id, parent_id, directory, title, time_archived) values (?, ?, ?, ?, ?)",
                ("session-1", None, "/tmp/project", "Project", None),
            )
            conn.execute(
                "insert into message(id, session_id, time_created, data) values (?, ?, ?, ?)",
                (
                    "message-1",
                    "session-1",
                    now_ms,
                    json.dumps(
                        {
                            "role": "assistant",
                            "modelID": "anthropic/claude-sonnet-4-6",
                            "tokens": {
                                "input": 100,
                                "output": 25,
                                "reasoning": 5,
                                "cache": {"read": 20, "write": 10},
                            },
                        }
                    ),
                ),
            )
            conn.commit()

        with patch.dict(agentcat.os.environ, {"XDG_DATA_HOME": str(data_home)}):
            snapshot = agentcat.opencode_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 1)
        self.assertEqual(snapshot["tokens"]["totalTokens"], 160)
        self.assertEqual(snapshot["tokens"]["week"], 160)
        self.assertEqual(snapshot["models"]["anthropic/claude-sonnet-4-6"]["inputTokens"], 100)
        self.assertEqual(snapshot["models"]["anthropic/claude-sonnet-4-6"]["week"], 160)

    def test_copilot_snapshot_reads_legacy_and_vscode_transcript_tokens(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        legacy_dir = agentcat.HOME / ".copilot" / "session-state" / "legacy-session"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "events.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session.model_change",
                            "timestamp": now,
                            "data": {"newModel": "gpt-4.1"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant.message",
                            "timestamp": now,
                            "data": {"messageId": "assistant-1", "outputTokens": 75},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        transcript_dir = (
            agentcat.copilot_workspace_storage_dirs()[0]
            / "workspace-1"
            / "GitHub.copilot-chat"
            / "transcripts"
        )
        transcript_dir.mkdir(parents=True)
        (transcript_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "session.start", "timestamp": now, "data": {"sessionId": "session-2", "producer": "copilot-agent"}}),
                    json.dumps({"type": "user.message", "timestamp": now, "data": {"content": "abcd" * 10}}),
                    json.dumps(
                        {
                            "type": "assistant.message",
                            "timestamp": now,
                            "data": {
                                "messageId": "assistant-2",
                                "content": "done",
                                "reasoningText": "thinking",
                                "toolRequests": [{"toolCallId": "call_abc", "name": "read_file"}],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        snapshot = agentcat.copilot_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["events"], 2)
        self.assertEqual(snapshot["models"]["gpt-4.1"]["outputTokens"], 75)
        self.assertEqual(snapshot["models"]["gpt-4.1"]["week"], 75)
        self.assertGreater(snapshot["models"]["copilot-openai-auto"]["inputTokens"], 0)
        self.assertGreater(snapshot["models"]["copilot-openai-auto"]["week"], 0)

    def test_copilot_is_absent_with_only_vscode_workspaces(self) -> None:
        # Every VS Code user has workspaceStorage folders; without a Copilot
        # log they are not evidence of Copilot (owner report 2026-10-02).
        workspace_dir = agentcat.copilot_workspace_storage_dirs()[0] / "workspace-only"
        workspace_dir.mkdir(parents=True)
        (workspace_dir / "workspace.json").write_text(
            json.dumps({"folder": "file:///Users/example/project"}), encoding="utf-8"
        )
        (agentcat.HOME / ".copilot" / "skills").mkdir(parents=True)

        snapshot = agentcat.copilot_snapshot()

        self.assertEqual(snapshot["status"], "not_found")
        self.assertEqual((snapshot.get("projects") or {}).get("items") or [], [])
        self.assertEqual(snapshot["sources"]["workspaceFolders"], 1)

    def test_process_scan_agent_entrypoint_fixtures(self) -> None:
        fixtures = (
            ("/opt/bin/codex --prompt hello", "codex"),
            ("node /opt/node_modules/@openai/codex/bin/codex.js", "codex"),
            ("node /opt/node_modules/@openai/codex/bin/codex.mjs", "codex"),
            ("node /opt/node_modules/@openai/codex/bin/codex.cjs", "codex"),
            ("/opt/bin/claude --prompt hello", "claude"),
            ("node /opt/node_modules/@anthropic-ai/claude-code/cli.js", "claude"),
            ("node /opt/node_modules/@anthropic-ai/claude-code/cli.mjs", "claude"),
            ("node /opt/node_modules/@anthropic-ai/claude-code/cli.cjs", "claude"),
            ("node /opt/node_modules/@google/gemini-cli/dist/index.js", "gemini"),
            ("node /opt/node_modules/@google/gemini-cli/dist/index.mjs", "gemini"),
            ("node /opt/node_modules/@google/gemini-cli/dist/index.cjs", "gemini"),
            ("/opt/bin/gemini", "gemini"),
            ("/opt/bin/agy", "antigravity"),
            ("/opt/bin/antigravity-cli", "antigravity"),
            ("/opt/bin/kimi-code", "kimi"),
            ("/opt/bin/grok-code", "grok"),
            ("/opt/bin/grock", "grok"),
            ("/opt/bin/hermes", "hermes"),
            ("python3.9 /opt/venv/bin/hermes", "hermes"),
            ("/opt/bin/opencode", "opencode"),
            ("node /opt/node_modules/opencode-ai/bin/opencode", "opencode"),
            ("/opt/bin/copilot", "copilot"),
            ("node /opt/node_modules/@github/copilot/index.js", "copilot"),
            ("node /opt/node_modules/@github/copilot/index.mjs", "copilot"),
            ("node /opt/node_modules/@github/copilot/index.cjs", "copilot"),
            ("bun run /opt/node_modules/@github/copilot/index.js", "copilot"),
            ("deno run /opt/node_modules/@anthropic-ai/claude-code/cli.js", "claude"),
        )
        for command, provider in fixtures:
            with self.subTest(command=command):
                self.assertEqual(agentcat.classify_process(command, windows=False), provider)
        for provider in ("opencode", "copilot", "hermes"):
            with self.subTest(provider=provider):
                self.assertEqual(agentcat.classify_process(
                    '"C:\\Program Files\\Agents\\' + provider + '.exe"', windows=True
                ), provider)

    def test_process_scan_rejects_report_scripts_and_argument_mentions(self) -> None:
        for interpreter in ("python", "python3", "python3.9", "node", "bun", "deno"):
            for script in (
                "~/scripts/claude_report.py",
                "/home/example/codex/report.js",
                "/home/example/claude-code/report.js",
                "/opt/@anthropic-ai/claude-code-backup/cli.js",
                "/opt/@openai/codex-report/bin/codex.js",
                "/opt/@github/copilot-backup/index.js",
                "/opt/@google/gemini-cli-report/dist/index.js",
                "worker.js --prompt claude",
                "worker.js /opt/@anthropic-ai/claude-code/cli.js",
                "-e claude",
            ):
                command = interpreter + " " + script
                with self.subTest(command=command):
                    self.assertIsNone(agentcat.classify_process(command, windows=False))
        for command in ("python3 -c claude", "python3 -m claude", "python3 -cpass claude", "python3 -mhttp.server codex", "echo claude", "node --require claude worker.js"):
            with self.subTest(command=command):
                self.assertIsNone(agentcat.classify_process(command, windows=False))

    def test_process_scan_new_providers_use_existing_motion_logic(self) -> None:
        for provider in ("opencode", "copilot"):
            for cpu, state, stage in ((0.0, "S", "walking"), (4.0, "R", "running")):
                completed = agentcat.subprocess.CompletedProcess(
                    args=["ps"], returncode=0, stderr="",
                    stdout=f"101 1 {cpu} 1024 {state} /opt/bin/{provider}\n"
                           "102 1 30.0 1024 R python3 ~/scripts/claude_report.py\n",
                )
                with self.subTest(provider=provider, stage=stage), \
                     patch.object(agentcat, "IS_WINDOWS", False), \
                     patch.object(agentcat.subprocess, "run", return_value=completed), \
                     patch.object(agentcat, "safe_runtime_modes_snapshot", return_value=[]):
                    snapshot = agentcat.terminal_activity_snapshot()
                self.assertEqual(snapshot["processCount"], 1)
                self.assertEqual(snapshot["countsByProvider"][provider], 1)
                self.assertEqual(snapshot["countsByProvider"]["claude"], 0)
                self.assertEqual(snapshot["motionStage"], stage)
                self.assertEqual(snapshot["processes"][0]["kind"], provider)

    def test_windows_process_scan_opencode_and_copilot_running(self) -> None:
        for provider, command in (
            ("opencode", r'C:\Tools\opencode.exe'),
            ("copilot", r'node.exe C:\Tools\node_modules\@github\copilot\index.js'),
        ):
            completed = agentcat.subprocess.CompletedProcess(
                ["powershell.exe"], 0,
                json.dumps([{"ProcessId": 101, "CommandLine": command,
                             "CpuPercent": 4, "WorkingSetSize": 1024}]), "",
            )
            with self.subTest(provider=provider), \
                 patch.object(agentcat.subprocess, "run", return_value=completed), \
                 patch.object(agentcat, "safe_runtime_modes_snapshot", return_value=[]):
                snapshot = agentcat.terminal_activity_snapshot_windows()
            self.assertEqual(snapshot["countsByProvider"][provider], 1)
            self.assertEqual(snapshot["motionStage"], "running")
            self.assertEqual(snapshot["processes"][0]["state"], "running")

    def test_classify_gemini_node_wrapper_processes(self) -> None:
        self.assertEqual(
            agentcat.classify_process("node --no-warnings=DEP0040 /opt/homebrew/bin/gemini"),
            "gemini",
        )
        self.assertEqual(
            agentcat.classify_process(
                "/opt/homebrew/Cellar/node/25.8.1_1/bin/node --no-warnings=DEP0040 /opt/homebrew/bin/gemini"
            ),
            "gemini",
        )

    def test_classify_windows_kimi_and_grok_executable_names(self) -> None:
        with patch.object(agentcat, "IS_WINDOWS", True):
            for name, provider in (("kimi", "kimi"), ("kimi-code", "kimi"), ("grok", "grok"), ("grok-code", "grok")):
                for suffix in ("", ".exe", ".cmd"):
                    command = f'"C:\\Program Files\\Agent Tools\\{name}{suffix}" --prompt hello'
                    with self.subTest(command=command):
                        self.assertEqual(agentcat.classify_process(command), provider)
                        self.assertEqual(
                            agentcat.classify_process(f'"C:\\Program Files\\nodejs\\node.exe" --no-warnings {command}'),
                            provider,
                        )

    def test_classify_windows_ignores_argument_only_kimi_and_grok_mentions(self) -> None:
        commands = (
            'notepad.exe --prompt "grok kimi-code"',
            'node.exe worker.js --prompt "grok kimi-code"',
            'node.exe worker.js --prompt "@google/gemini @openai/codex @anthropic-ai/claude claude-code"',
            'node.exe worker.js --prompt "/.gemini/antigravity-cli/ com.google.antigravity"',
            'node.exe --eval grok',
            'node.exe --print kimi',
            'node.exe --require grok worker.js',
            r'"C:\grok\worker.exe" --prompt kimi-code',
            'powershell.exe -Command "grok.exe kimi-code.exe"',
            'python.exe agentcat --prompt grok',
            r'"C:\Agent Cat\agent-cat-windows.exe" --prompt grok',
            r'node.exe C:\agentcat-connectors\bin\agentcat --prompt grok',
        )
        with patch.object(agentcat, "IS_WINDOWS", True):
            for command in commands:
                with self.subTest(command=command):
                    self.assertIsNone(agentcat.classify_process(command))

    def test_classify_antigravity_cli_processes_as_antigravity(self) -> None:
        self.assertEqual(
            agentcat.classify_process("agy --print hello"),
            "antigravity",
        )
        self.assertEqual(
            agentcat.classify_process("/Users/me/.local/bin/agy --prompt hello"),
            "antigravity",
        )
        self.assertEqual(
            agentcat.classify_process(r'"C:\Users\me\.local\bin\agy.exe" --print hello'),
            "antigravity",
        )
        self.assertIsNone(
            agentcat.classify_process("/Applications/Antigravity.app/Contents/MacOS/antigravity"),
        )
        self.assertIsNone(
            agentcat.classify_process(
                "/Applications/Antigravity.app/Contents/Frameworks/Antigravity Helper.app/Contents/MacOS/Antigravity Helper"
            ),
        )

    def test_classify_ignores_codex_desktop_electron_helpers_on_windows(self) -> None:
        self.assertIsNone(
            agentcat.classify_process(
                r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\Codex.exe"'
            )
        )
        self.assertIsNone(
            agentcat.classify_process(
                r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\Codex.exe" --type=renderer --user-data-dir="C:\Users\me\AppData\Roaming\Codex"'
            )
        )
        self.assertEqual(
            agentcat.classify_process(
                r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\resources\codex.exe" app-server --analytics-default-enabled'
            ),
            "codex",
        )

    def test_classify_ignores_vscode_chatgpt_extension_codex_server(self) -> None:
        self.assertIsNone(
            agentcat.classify_process(
                "/Applications/ChatGPT.app/Contents/Frameworks/Codex Helper.app/Contents/MacOS/codex"
            )
        )
        self.assertIsNone(
            agentcat.classify_process(
                r"c:\Users\me\.vscode\extensions\openai.chatgpt-26.513.21555-win32-x64\bin\windows-x86_64\codex.exe app-server --analytics-default-enabled"
            )
        )

    def test_classify_ignores_mac_codex_desktop_helpers(self) -> None:
        # Real lines, 2026-12-28. A path is cut at its first space, so "Codex Framework"
        # and "Codex Computer Use" looked like the CLI: 38 shown, 24 running.
        app = "/Applications/Codex.app/Contents"
        framework = f"{app}/Frameworks/Codex Framework.framework/Versions/159.0.8154.113/Helpers"
        for command in (
            f"{app}/MacOS/Codex",
            f"{framework}/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif) --type=gpu-process",
            f"{framework}/Codex (Aperitif Renderer).app/Contents/MacOS/Codex (Aperitif Renderer) --type=renderer",
            f"{app}/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex -c features.code_mode_host=true app-server --analytics-default-enabled",
            f"{app}/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server --listen stdio://",
            f'{app}/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex -c forced_login_method="chatgpt" exec-server --con',
            "/Users/me" + f"{app}/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server",
            "/Users/me/.codex/computer-use/Codex Computer Use.app/Contents/MacOS/SkyComputerUseService",
        ):
            with self.subTest(command):
                self.assertIsNone(agentcat.classify_process(command))
        for command in (
            "codex --no-daemon -c shell_environment_policy.set.SSH_CONNECTION=''",
            "/opt/homebrew/bin/codex exec fix the build",
            "codex exec look at /Applications/Codex.app/Contents/Frameworks and ~/.codex/computer-use/",
            f"{app}/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex exec fix the build",
        ):
            with self.subTest(command):
                self.assertEqual(agentcat.classify_process(command), "codex")

    def test_activity_leaves_out_the_quota_checks_this_daemon_runs(self) -> None:
        if agentcat.IS_WINDOWS:
            self.skipTest("posix ps path")
        listing = (f"  10     1   3.0  2048 S    claude\n"
                   f"  11  {os.getpid()}  90.0  4096 R    /Users/me/.local/bin/claude -p /usage --no-session-persistence\n"
                   f"  12  {os.getpid()}  50.0  4096 R    codex app-server\n")
        completed = agentcat.subprocess.CompletedProcess(["/bin/ps"], 0, stdout=listing, stderr="")
        with patch.object(agentcat.subprocess, "run", return_value=completed) as run:
            activity = agentcat.terminal_activity_snapshot()
        self.assertEqual([row["pid"] for row in activity["processes"]], [10])
        self.assertGreaterEqual(run.call_args.kwargs["timeout"], 10)

    def test_classify_ignores_codex_desktop_stdio_app_servers(self) -> None:
        self.assertIsNone(
            agentcat.classify_process(
                r'"C:\Users\me\AppData\Local\OpenAI\Codex\bin\76ac88818493fc45\codex.exe" app-server --listen stdio://'
            )
        )

    def test_windows_activity_ignores_codex_desktop_helper_processes(self) -> None:
        completed = agentcat.subprocess.CompletedProcess(
            args=["powershell.exe"],
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "ProcessId": 6036,
                        "ParentProcessId": 14000,
                        "Name": "Codex.exe",
                        "CommandLine": r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\Codex.exe"',
                        "CpuPercent": 0,
                    },
                    {
                        "ProcessId": 8044,
                        "ParentProcessId": 6036,
                        "Name": "Codex.exe",
                        "CommandLine": r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\Codex.exe" --type=renderer',
                        "CpuPercent": 0,
                    },
                    {
                        "ProcessId": 13496,
                        "ParentProcessId": 6036,
                        "Name": "codex.exe",
                        "CommandLine": r'"C:\Program Files\WindowsApps\OpenAI.Codex_26.513.4821.0_x64__2p2nqsd0c76g0\app\resources\codex.exe" app-server --analytics-default-enabled',
                        "CpuPercent": 0,
                    },
                    {
                        "ProcessId": 38772,
                        "ParentProcessId": 14196,
                        "Name": "codex.exe",
                        "CommandLine": r"c:\Users\me\.vscode\extensions\openai.chatgpt-26.513.21555-win32-x64\bin\windows-x86_64\codex.exe app-server --analytics-default-enabled",
                        "CpuPercent": 0,
                    },
                    {
                        "ProcessId": 23020,
                        "ParentProcessId": 21436,
                        "Name": "codex.exe",
                        "CommandLine": r'"C:\Users\me\AppData\Local\OpenAI\Codex\bin\76ac88818493fc45\codex.exe" app-server --listen stdio://',
                        "CpuPercent": 0,
                    },
                ]
            ),
            stderr="",
        )

        with patch.object(agentcat.subprocess, "run", return_value=completed):
            snapshot = agentcat.terminal_activity_snapshot_windows()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["processCount"], 1)
        self.assertEqual(snapshot["countsByProvider"]["codex"], 1)
        self.assertEqual(snapshot["processes"][0]["pid"], 13496)

    def test_motion_stage_uses_granular_activity_thresholds(self) -> None:
        self.assertEqual(agentcat.motion_stage(0, 100, 10), "sleeping")
        self.assertEqual(agentcat.motion_stage(1, 0, 0), "walking")
        self.assertEqual(agentcat.motion_stage(1, 6.9, 0), "walking")
        self.assertEqual(agentcat.motion_stage(1, 7, 0), "walking")
        self.assertEqual(agentcat.motion_stage(1, 22, 0), "walking")
        self.assertEqual(agentcat.motion_stage(1, 7, 0, recent_activity=True), "running")
        self.assertEqual(agentcat.motion_stage(1, 21.9, 0, recent_activity=True), "running")
        self.assertEqual(agentcat.motion_stage(1, 22, 0, recent_activity=True), "sprinting")
        self.assertEqual(agentcat.motion_stage(1, 0, 2), "running")
        self.assertEqual(agentcat.motion_stage(1, 0, 6), "sprinting")

    def test_terminal_activity_snapshot_reports_memory_usage(self) -> None:
        completed = agentcat.subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout=(
                "101 1 3.5 524288 R /opt/homebrew/bin/codex --model gpt-5.5\n"
                "102 1 1.0 262144 S /opt/homebrew/bin/claude\n"
                "103 1 0.5 131072 S /opt/homebrew/bin/gemini\n"
            ),
            stderr="",
        )

        with patch.object(agentcat, "IS_WINDOWS", False), patch.object(
            agentcat.subprocess, "run", return_value=completed
        ):
            snapshot = agentcat.terminal_activity_snapshot()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["totalMemoryBytes"], 939_524_096)
        self.assertEqual(snapshot["memoryBytesByProvider"]["codex"], 536_870_912)
        self.assertEqual(snapshot["memoryBytesByProvider"]["claude"], 268_435_456)
        self.assertEqual(snapshot["memoryBytesByProvider"]["gemini"], 134_217_728)
        self.assertEqual(snapshot["processes"][0]["memoryBytes"], 536_870_912)
        self.assertEqual(snapshot["processes"][0]["rssKilobytes"], 524_288)
        self.assertEqual(snapshot["processes"][0]["command"], "codex pid 101")
        self.assertNotIn("gpt-5.5", snapshot["processes"][0]["command"])

    def test_windows_activity_prefers_pwsh_and_configured_timeout(self) -> None:
        (agentcat.AGENTCAT_HOME / "settings.json").write_text(
            json.dumps({"windowsProcessScanTimeoutSeconds": 8}),
            encoding="utf-8",
        )
        completed = agentcat.subprocess.CompletedProcess(
            args=["pwsh.exe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "ProcessId": 301,
                    "ParentProcessId": 0,
                    "Name": "claude",
                    "Path": "C:\\Users\\me\\AppData\\Local\\Programs\\Claude\\claude.exe",
                    "CpuPercent": 0,
                    "WorkingSetSize": 12_345_678,
                }
            ),
            stderr="",
        )
        run_calls = []

        def which(name):
            return "C:\\Program Files\\PowerShell\\7\\pwsh.exe" if name == "pwsh.exe" else None

        def run(*args, **kwargs):
            run_calls.append((args, kwargs))
            return completed

        with patch.object(agentcat.shutil, "which", side_effect=which), patch.object(
            agentcat.subprocess, "run", side_effect=run
        ):
            snapshot = agentcat.terminal_activity_snapshot_windows()

        command = run_calls[0][0][0]
        kwargs = run_calls[0][1]
        self.assertEqual(command[0], "C:\\Program Files\\PowerShell\\7\\pwsh.exe")
        self.assertIn("Get-Process", command[-1])
        self.assertLess(command[-1].index("Get-Process"), command[-1].index("Get-CimInstance Win32_Process"))
        self.assertEqual(kwargs["timeout"], 8.0)
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["scanSource"], "powershell-get-process")
        self.assertEqual(snapshot["countsByProvider"]["claude"], 1)
        self.assertEqual(snapshot["totalMemoryBytes"], 12_345_678)
        self.assertEqual(snapshot["memoryBytesByProvider"]["claude"], 12_345_678)
        self.assertEqual(snapshot["processes"][0]["command"], "claude pid 301")
        self.assertNotIn("Claude", snapshot["processes"][0]["command"])

    def test_windows_activity_keeps_commandline_wrapper_detection(self) -> None:
        completed = agentcat.subprocess.CompletedProcess(
            args=["pwsh.exe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "ProcessId": 302,
                    "ParentProcessId": 1,
                    "Name": "node.exe",
                    "CommandLine": "node C:\\Users\\me\\AppData\\Roaming\\npm\\node_modules\\@google\\gemini-cli\\index.js",
                    "CpuPercent": 0,
                    "WorkingSetSize": 10_000_000,
                }
            ),
            stderr="",
        )

        with patch.object(agentcat.shutil, "which", return_value="pwsh.exe"), patch.object(
            agentcat.subprocess, "run", return_value=completed
        ):
            snapshot = agentcat.terminal_activity_snapshot_windows()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["countsByProvider"]["gemini"], 1)
        self.assertEqual(snapshot["memoryBytesByProvider"]["gemini"], 10_000_000)

    def test_windows_activity_falls_back_to_tasklist_when_powershell_times_out(self) -> None:
        tasklist = agentcat.subprocess.CompletedProcess(
            args=["tasklist.exe"],
            returncode=0,
            stdout=(
                '"codex.exe","101","Console","1","12,345 K"\n'
                '"claude.exe","102","Console","1","9,000 K"\n'
                '"gemini.exe","103","Console","1","8,000 K"\n'
                '"agy.exe","104","Console","1","7,000 K"\n'
            ),
            stderr="",
        )
        run_calls = []

        def run(args, **kwargs):
            run_calls.append((args, kwargs))
            if args[0] == "powershell.exe":
                raise agentcat.subprocess.TimeoutExpired(args, kwargs["timeout"])
            return tasklist

        with patch.object(agentcat.shutil, "which", return_value=None), patch.object(
            agentcat.subprocess, "run", side_effect=run
        ):
            snapshot = agentcat.terminal_activity_snapshot_windows()

        self.assertEqual(run_calls[0][0][0], "powershell.exe")
        self.assertEqual(run_calls[1][0][0], "tasklist.exe")
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["scanSource"], "tasklist")
        self.assertIn("PowerShell scan failed", snapshot["scanWarning"])
        self.assertEqual(snapshot["processCount"], 4)
        self.assertEqual(snapshot["countsByProvider"], {"codex": 1, "claude": 1, "gemini": 1, "antigravity": 1})
        self.assertEqual(snapshot["totalMemoryBytes"], 37_217_280)

    def test_windows_activity_candidate_filter_accepts_kimi_grok_and_node_only_by_name(self) -> None:
        completed = agentcat.subprocess.CompletedProcess(["powershell.exe"], 0, "[]", "")
        with patch.object(agentcat.subprocess, "run", return_value=completed) as run:
            agentcat.terminal_activity_snapshot_windows()
        script = run.call_args.args[0][-1]
        pattern = agentcat.re.search(r"\$candidatePattern = '([^']+)'", script).group(1)
        for name in ("kimi", "kimi-code", "grok", "grok-code", "hermes", "opencode", "copilot", "node", "bun", "deno", "python", "python3", "python3.9"):
            for suffix in ("", ".exe", ".cmd"):
                with self.subTest(name=name, suffix=suffix):
                    self.assertRegex(name + suffix, pattern)
        for name in ("powershell.exe", "agent-cat-windows.exe", "grok-helper.exe", "notepad.exe --prompt grok"):
            with self.subTest(name=name):
                self.assertNotRegex(name, pattern)
        # Both scan paths use the same image-name gate. Native results must not
        # suppress the CIM query needed to identify simultaneous Node wrappers.
        self.assertIn("$_.ProcessName -match $candidatePattern", script)
        self.assertIn("$_.Name -match $candidatePattern", script)
        self.assertIn("if ($includeNative -or ($processes | Where-Object", script)
        self.assertNotIn("CommandLine = $_.Path", script)

    def test_windows_activity_counts_kimi_grok_and_wrappers_with_spaced_paths(self) -> None:
        items = [
            {"ProcessId": 501, "Name": "kimi-code", "Path": r"C:\Program Files\Kimi Code\kimi-code.exe"},
            {"ProcessId": 502, "Name": "grok", "Path": r"C:\Program Files\Grok CLI\grok.exe"},
            {"ProcessId": 503, "Name": "grok.cmd", "CommandLine": r'"C:\Users\Test User\bin\grok.cmd" --prompt hello'},
            {"ProcessId": 504, "Name": "node.exe", "CommandLine": r'"C:\Program Files\nodejs\node.exe" --no-warnings "C:\Users\Test User\bin\grok" --prompt hello'},
            {"ProcessId": 505, "Name": "node.exe", "CommandLine": r'node.exe "C:\Tools\worker.js" --prompt "grok kimi"'},
            {"ProcessId": 506, "Name": "powershell.exe", "CommandLine": 'powershell.exe -Command "grok.exe kimi-code.exe"'},
            {"ProcessId": 507, "Name": "agent-cat-windows", "Path": r"C:\Program Files\Agent Cat\agent-cat-windows.exe"},
            {"ProcessId": 512, "Name": "node.exe", "CommandLine": 'node.exe worker.js --prompt "@google/gemini claude-code"'},
            {"ProcessId": 513, "Name": "node.exe", "CommandLine": 'node.exe --eval grok'},
        ]
        for pid, name in enumerate(("codex", "claude", "gemini", "agy"), 508):
            items.append({"ProcessId": pid, "Name": name, "Path": f"C:\\Program Files\\Agent Tools\\{name}.exe"})
        for item in items:
            item.update({"WorkingSetSize": 4096, "CpuPercent": 1})
        completed = agentcat.subprocess.CompletedProcess(["powershell.exe"], 0, json.dumps(items), "")
        with patch.object(agentcat, "IS_WINDOWS", True), patch.object(agentcat.subprocess, "run", return_value=completed):
            snapshot = agentcat.terminal_activity_snapshot_windows()
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["processCount"], 8)
        self.assertEqual(snapshot["countsByProvider"], {"codex": 1, "claude": 1, "gemini": 1, "antigravity": 1, "kimi": 1, "grok": 3})
        self.assertEqual(snapshot["memoryBytesByProvider"]["grok"], 3 * 4096)
        self.assertEqual({row["pid"] for row in snapshot["processes"]}, {501, 502, 503, 504, 508, 509, 510, 511})
        for row in snapshot["processes"]:
            self.assertEqual(row["command"], f'{row["kind"]} pid {row["pid"]}')

    def test_windows_activity_tasklist_counts_kimi_grok_without_helpers(self) -> None:
        names = ("kimi.exe", "kimi-code.exe", "grok.exe", "grok.cmd", "grok-code.exe", "grok-code.cmd", "node.exe", "agent-cat-windows.exe", "powershell.exe", "grok-helper.exe")
        tasklist = agentcat.subprocess.CompletedProcess(
            ["tasklist.exe"], 0,
            "\n".join(f'"{name}","{pid}","Console","1","4 K"' for pid, name in enumerate(names, 601)), "",
        )
        with patch.object(agentcat, "IS_WINDOWS", True), patch.object(
            agentcat.subprocess, "run", side_effect=[agentcat.subprocess.TimeoutExpired("powershell.exe", 8), tasklist]
        ):
            snapshot = agentcat.terminal_activity_snapshot_windows()
        self.assertEqual(snapshot["scanSource"], "tasklist")
        self.assertEqual(snapshot["processCount"], 6)
        self.assertEqual(snapshot["countsByProvider"]["kimi"], 2)
        self.assertEqual(snapshot["countsByProvider"]["grok"], 4)
        self.assertEqual(snapshot["totalMemoryBytes"], 6 * 4096)

    def test_claude_runtime_limits_reads_statusline_event(self) -> None:
        agentcat.store_event(
            "claude",
            "claude-statusline",
            "statusline",
            {
                "message": "must be redacted",
                "context_window": {"context_window_size": 1000000},
                "rate_limits": {
                    "five_hour": {"used_percentage": 4, "resets_at": 1770000300},
                    "seven_day": {"used_percentage": 10, "resets_at": 1770000400},
                },
            },
        )

        limits = agentcat.claude_runtime_limits()

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["sessionTokens"], 1000000)
        self.assertEqual(limits["shortUsedPercent"], 4.0)
        self.assertEqual(limits["shortWindowMinutes"], 300)
        self.assertEqual(limits["weeklyUsedPercent"], 10.0)
        self.assertEqual(limits["weeklyResetAt"], 1770000400)
        self.assertTrue(limits["stale"])
        self.assertEqual(limits["reason"], "statusline_window_reset")
        self.assertIsNotNone(limits["updatedAt"])
        self.assertEqual([quota["id"] for quota in limits["quotas"]], ["claude:five_hour", "claude:seven_day", "claude:session"])
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 96.0)
        self.assertEqual(limits["quotas"][1]["remainingPercent"], 90.0)
        self.assertEqual(limits["quotas"][2]["limit"], 1000000.0)

    def test_claude_statusline_freshness_uses_event_age_at_cutoff(self) -> None:
        captured = 1791400000
        with patch.object(agentcat.time, "time", return_value=captured):
            agentcat.store_event("claude", "claude-statusline", "statusline", {
                "timestamp": captured + 86400,
                "rate_limits": {"five_hour": {"used_percentage": 42}},
            })
        for age, stale in ((0, False), (agentcat.LIVE_LIMITS_MAX_AGE_SECONDS, False),
                           (agentcat.LIVE_LIMITS_MAX_AGE_SECONDS + 1, True),
                           (90 * 86400, True), (-60, True)):
            with self.subTest(age=age), patch.object(agentcat.time, "time", return_value=captured + age):
                limits = agentcat.claude_runtime_limits()
                self.assertEqual(limits["updatedAt"], agentcat.iso_from_timestamp(captured))
                self.assertEqual(limits["stale"], stale)
                self.assertEqual(limits["shortUsedPercent"], 42)
                if stale:
                    self.assertEqual(limits["reason"], "statusline_stale")
                else:
                    self.assertNotIn("reason", limits)
                fallback = agentcat.prefer_live_limits(agentcat.empty_limits("error", "offline"), limits)
                self.assertEqual(fallback["stale"], stale)
                self.assertEqual(fallback["updatedAt"], limits["updatedAt"])
        live = agentcat.empty_limits("auto")
        live.update(shortUsedPercent=5, stale=False)
        self.assertEqual(agentcat.prefer_live_limits(live, limits)["shortUsedPercent"], 5)
        self.assertFalse(agentcat.prefer_live_limits(live, limits)["stale"])

    def test_claude_statusline_reset_boundary_marks_any_window_stale(self) -> None:
        captured = 1791400000
        for window in ("five_hour", "seven_day", "seven_day_sonnet"):
            for offset in (-1, 0, 1):
                with self.subTest(window=window, offset=offset), patch.object(
                        agentcat.time, "time", return_value=captured):
                    agentcat.store_event("claude", "claude-statusline", "statusline", {
                        "rate_limits": {
                            "five_hour": {"used_percentage": 42, "resets_at": captured + 300},
                            window: {"used_percentage": 50, "resets_at": captured + offset},
                        },
                    })
                    limits = agentcat.claude_runtime_limits()
                    self.assertEqual(limits["stale"], offset <= 0)
                    self.assertEqual(limits["updatedAt"], agentcat.iso_from_timestamp(captured))
                    if offset <= 0:
                        self.assertEqual(limits["reason"], "statusline_window_reset")
                    else:
                        self.assertNotIn("reason", limits)

    def test_claude_statusline_invalid_event_timestamp_is_stale(self) -> None:
        agentcat.store_event("claude", "claude-statusline", "statusline", {
            "rate_limits": {"five_hour": {"used_percentage": 42}},
        })
        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as connection:
            connection.execute("update events set ts = 'invalid' where source = 'claude-statusline'")
            connection.commit()
        limits = agentcat.claude_runtime_limits()
        self.assertTrue(limits["stale"])
        self.assertIsNone(limits["updatedAt"])

    def test_sanitize_payload_redacts_content_but_keeps_limit_metadata(self) -> None:
        sanitized = agentcat.sanitize_payload(
            {
                "prompt": "secret",
                "messages": [{"content": "secret"}],
                "rate_limits": {"seven_day": {"used_percentage": 10}},
                "context_window": {"context_window_size": 1000000},
            }
        )

        self.assertEqual(sanitized["prompt"], "[redacted]")
        self.assertEqual(sanitized["messages"], "[redacted]")
        self.assertEqual(sanitized["rate_limits"]["seven_day"]["used_percentage"], 10)
        self.assertEqual(sanitized["context_window"]["context_window_size"], 1000000)

    def test_claude_hook_records_ultrathink_mode_without_prompt_text(self) -> None:
        payload = {
            "session_id": "session-1",
            "prompt": "please ultrathink about this private code",
            "cwd": "/private/project",
        }

        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(agentcat.command_claude_hook(agentcat.argparse.Namespace(event="UserPromptSubmit")), 0)

        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            stored_json = conn.execute("select payload_json from events").fetchone()[0]
        stored = json.loads(stored_json)

        self.assertEqual(stored["prompt"], "[redacted]")
        self.assertEqual(stored["cwd"], "[redacted]")
        self.assertEqual(stored["agentcatRuntimeMode"]["mode"], "ultrathink")
        self.assertEqual(stored["agentcatRuntimeMode"]["confidence"], "exact")
        self.assertEqual(stored["agentcatRuntimeMode"]["privacy"], "prompt_text_discarded")
        self.assertNotIn("private code", stored_json)

        modes = agentcat.runtime_modes_snapshot()
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0]["provider"], "claude")
        self.assertEqual(modes[0]["mode"], "ultrathink")
        self.assertEqual(modes[0]["confidence"], "exact")

    def test_claude_hook_records_ultracode_mode_without_prompt_text(self) -> None:
        payload = {
            "session_id": "session-1",
            "prompt": "please run ultra-code on this private code",
            "cwd": "/private/project",
        }

        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(agentcat.command_claude_hook(agentcat.argparse.Namespace(event="UserPromptSubmit")), 0)

        with closing(sqlite3.connect(agentcat.EVENTS_DB)) as conn:
            stored_json = conn.execute("select payload_json from events").fetchone()[0]
        stored = json.loads(stored_json)

        self.assertEqual(stored["prompt"], "[redacted]")
        self.assertEqual(stored["cwd"], "[redacted]")
        self.assertEqual(stored["agentcatRuntimeMode"]["mode"], "ultracode")
        self.assertEqual(stored["agentcatRuntimeMode"]["privacy"], "prompt_text_discarded")
        self.assertNotIn("private code", stored_json)

    def test_claude_hook_records_nested_effort_level(self) -> None:
        payload = {
            "session_id": "session-1",
            "effort": {"level": "xhigh"},
        }

        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(agentcat.command_claude_hook(agentcat.argparse.Namespace(event="SessionStart")), 0)

        modes = agentcat.runtime_modes_snapshot()
        self.assertEqual(modes[0]["provider"], "claude")
        self.assertEqual(modes[0]["mode"], "effort_xhigh")
        self.assertEqual(modes[0]["privacy"], "metadata_only")

    def test_codex_notify_records_xhigh_runtime_mode(self) -> None:
        payload = {
            "model": "gpt-5.5",
            "model_reasoning_effort": "xhigh",
        }

        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(agentcat.command_codex_notify(agentcat.argparse.Namespace()), 0)

        modes = agentcat.runtime_modes_snapshot()
        self.assertEqual(modes[0]["provider"], "codex")
        self.assertEqual(modes[0]["mode"], "effort_xhigh")
        self.assertEqual(modes[0]["source"], "codex-notify")
        self.assertEqual(modes[0]["privacy"], "metadata_only")

    def test_codex_config_runtime_mode_requires_active_codex_process(self) -> None:
        codex_dir = agentcat.HOME / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model_reasoning_effort = "xhigh"\n', encoding="utf-8")

        self.assertEqual(agentcat.runtime_modes_snapshot(active_providers=[]), [])

        modes = agentcat.runtime_modes_snapshot(active_providers=["codex"])
        self.assertEqual(modes[0]["provider"], "codex")
        self.assertEqual(modes[0]["mode"], "effort_xhigh")
        self.assertEqual(modes[0]["confidence"], "config_default")
        self.assertEqual(modes[0]["source"], "codex-config")

    def test_claude_stop_hook_clears_runtime_mode(self) -> None:
        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps({"prompt": "ultrathink"}))):
            agentcat.command_claude_hook(agentcat.argparse.Namespace(event="UserPromptSubmit"))
        self.assertEqual(agentcat.runtime_modes_snapshot()[0]["mode"], "ultrathink")

        with patch.object(agentcat.sys, "stdin", io.StringIO("{}")):
            agentcat.command_claude_hook(agentcat.argparse.Namespace(event="Stop"))

        self.assertEqual(agentcat.runtime_modes_snapshot(), [])

    def test_terminal_activity_snapshot_includes_runtime_modes(self) -> None:
        with patch.object(agentcat.sys, "stdin", io.StringIO(json.dumps({"prompt": "ultrathink"}))):
            agentcat.command_claude_hook(agentcat.argparse.Namespace(event="UserPromptSubmit"))

        completed = agentcat.subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout="102 1 1.0 262144 S /opt/homebrew/bin/claude\n",
            stderr="",
        )

        with patch.object(agentcat, "IS_WINDOWS", False), patch.object(
            agentcat.subprocess, "run", return_value=completed
        ):
            snapshot = agentcat.terminal_activity_snapshot()

        self.assertEqual(snapshot["runtimeModes"][0]["mode"], "ultrathink")
        self.assertEqual(snapshot["runtimeModes"][0]["privacy"], "prompt_text_discarded")

    def test_terminal_activity_snapshot_includes_codex_config_runtime_mode_when_active(self) -> None:
        codex_dir = agentcat.HOME / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model_reasoning_effort = "xhigh"\n', encoding="utf-8")
        completed = agentcat.subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout="102 1 1.0 262144 R /opt/homebrew/bin/codex\n",
            stderr="",
        )

        with patch.object(agentcat, "IS_WINDOWS", False), patch.object(
            agentcat.subprocess, "run", return_value=completed
        ):
            snapshot = agentcat.terminal_activity_snapshot()

        self.assertEqual(snapshot["runtimeModes"][0]["provider"], "codex")
        self.assertEqual(snapshot["runtimeModes"][0]["mode"], "effort_xhigh")
        self.assertEqual(snapshot["runtimeModes"][0]["confidence"], "config_default")

    def test_runtime_hooks_do_not_block_on_snapshot_refresh(self) -> None:
        with patch.object(agentcat, "build_snapshot", side_effect=AssertionError("hook should not refresh snapshot")):
            self.assertEqual(agentcat.command_codex_notify(agentcat.argparse.Namespace()), 0)
            self.assertEqual(agentcat.command_claude_hook(agentcat.argparse.Namespace(event="Stop")), 0)
            self.assertEqual(agentcat.command_gemini_hook(agentcat.argparse.Namespace(event="Stop")), 0)

    def test_claude_statusline_does_not_block_on_snapshot_refresh(self) -> None:
        with patch.object(agentcat, "build_snapshot", side_effect=AssertionError("statusline should not refresh snapshot")):
            self.assertEqual(agentcat.command_claude_statusline(agentcat.argparse.Namespace()), 0)

    def test_setup_prompt_includes_install_skill_and_privacy_rules(self) -> None:
        prompt = agentcat.setup_prompt_text()

        self.assertIn("Codex", prompt)
        self.assertIn("Claude Code", prompt)
        self.assertIn("Gemini CLI", prompt)
        self.assertIn("agentcat snapshot --json", prompt)
        self.assertIn("skills/agentcat-usage", prompt)
        self.assertIn("Never store or report prompt text", prompt)

    def test_host_header_allow_list_accepts_loopback_any_port(self) -> None:
        for host in (
            "127.0.0.1",
            "127.0.0.1:8765",
            "127.0.0.1:9999",  # non-default --port must pass (port is stripped)
            "localhost",
            "localhost:8765",
            "localhost:12345",
            "::1",
            "[::1]",
            "[::1]:8765",
            "[::1]:54321",
            "LOCALHOST:8765",
            # Missing/empty Host is treated as local: the listener binds loopback
            # only, so the connection already originates on this machine.
            "",
            None,
        ):
            self.assertTrue(agentcat.host_header_allowed(host), host)

    def test_host_header_allow_list_rejects_rebinding(self) -> None:
        for host in (
            "evil.example.com",
            "attacker.local:8765",
            "192.168.1.10:8765",
            "127.0.0.1.evil.com",
        ):
            self.assertFalse(agentcat.host_header_allowed(host), host)

    def test_http_get_rejects_foreign_host_header_with_403(self) -> None:
        server = agentcat.ThreadingHTTPServer(("127.0.0.1", 0), agentcat.AgentCatHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/healthz",
                headers={"Host": "attacker.example.com"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=2.0)
            self.assertEqual(ctx.exception.code, 403)

            ok_request = urllib.request.Request(
                f"http://127.0.0.1:{port}/healthz",
                headers={"Host": "127.0.0.1"},
            )
            with urllib.request.urlopen(ok_request, timeout=2.0) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"ok\n")
        finally:
            server.shutdown()
            thread.join(timeout=2.0)
            server.server_close()

    def test_resolve_bind_host_forces_loopback(self) -> None:
        self.assertEqual(agentcat.resolve_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(agentcat.resolve_bind_host("::1"), "::1")
        self.assertEqual(agentcat.resolve_bind_host("localhost"), "localhost")
        self.assertEqual(agentcat.resolve_bind_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(agentcat.resolve_bind_host("192.168.0.5"), "127.0.0.1")
        self.assertEqual(agentcat.resolve_bind_host(""), "127.0.0.1")

    def test_auto_update_is_mandatory_for_a_managed_install(self) -> None:
        # Owner decision 2026-10-02: no opt-in, and a settings file cannot turn
        # it off. Only the developer kill switch can.
        install_dir = (agentcat.AGENTCAT_HOME / "connectors").resolve()
        install_dir.mkdir(parents=True)
        (install_dir / ("install.ps1" if agentcat.IS_WINDOWS else "install.sh")).write_text(
            "trusted", encoding="utf-8"
        )
        with patch.dict(agentcat.os.environ, {"AGENTCAT_CONNECTORS_DIR": str(install_dir)}), \
                patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir), \
                patch.object(agentcat, "agentcat_settings", return_value={"autoUpdate": {"enabled": False}}):
            agentcat.os.environ.pop("AGENTCAT_AUTO_UPDATE", None)
            agentcat.os.environ.pop("AGENTCAT_CONNECTOR_VERSION", None)
            enabled, reason = agentcat.auto_update_enabled_status()
            self.assertTrue(enabled, reason)

            agentcat.os.environ["AGENTCAT_AUTO_UPDATE"] = "0"
            killed, kill_reason = agentcat.auto_update_enabled_status()
            self.assertFalse(killed)
            self.assertIn("AGENTCAT_AUTO_UPDATE", kill_reason)

    def test_free_channel_opt_in_requires_managed_trusted_installer(self) -> None:
        install_dir = (agentcat.AGENTCAT_HOME / "connectors").resolve()
        install_dir.mkdir(parents=True)
        with patch.dict(agentcat.os.environ, {
            "AGENTCAT_AUTO_UPDATE": "1",
            "AGENTCAT_CONNECTOR_VERSION": "",
            "AGENTCAT_CONNECTORS_DIR": str(install_dir),
        }), patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir):
            enabled, reason = agentcat.auto_update_enabled_status()
            self.assertFalse(enabled)
            self.assertIn("trusted public-channel installer", reason)

            (install_dir / ("install.ps1" if agentcat.IS_WINDOWS else "install.sh")).write_text(
                "trusted", encoding="utf-8"
            )
            enabled_ok, _ = agentcat.auto_update_enabled_status()
            self.assertTrue(enabled_ok)

    def test_start_auto_update_install_executes_only_local_trusted_bootstrap(self) -> None:
        install_dir = agentcat.agentcat_connectors_dir()
        install_dir.mkdir(parents=True)
        script_name = "install.ps1" if agentcat.IS_WINDOWS else "install.sh"
        script_path = install_dir / script_name
        script_path.write_bytes(b"#!/bin/sh\necho hardened\n")
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return type("Proc", (), {"pid": 4242})()

        with patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir), \
                patch.object(agentcat.subprocess, "Popen", side_effect=fake_popen):
            proc = agentcat.start_auto_update_install("99.0.0")

        self.assertEqual(proc.pid, 4242)
        self.assertIn(str(script_path), [str(part) for part in captured["cmd"]])
        command_text = " ".join(str(part) for part in captured["cmd"]).lower()
        self.assertNotIn("curl", command_text)
        self.assertNotIn("irm", command_text)
        self.assertNotIn("iex", command_text)
        if not agentcat.IS_WINDOWS:
            self.assertTrue(captured["start_new_session"])
            self.assertEqual(captured["env"].get("AGENTCAT_PYTHON"), os.environ.get("AGENTCAT_PYTHON"))

    @unittest.skipUnless(os.name == "posix", "requires POSIX sessions and bash")
    def test_detached_auto_update_keeps_stdout_and_stderr_logs(self) -> None:
        install_dir = agentcat.agentcat_connectors_dir()
        install_dir.mkdir(parents=True)
        (install_dir / "install.sh").write_text(
            "#!/bin/bash\nprintf 'updated\\n'\nprintf 'diagnostic\\n' >&2\n", encoding="utf-8"
        )
        with patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir):
            proc = agentcat.start_auto_update_install("99.0.0")
            self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual((agentcat.AGENTCAT_HOME / "auto-update.out.log").read_text(), "updated\n")
        self.assertEqual((agentcat.AGENTCAT_HOME / "auto-update.err.log").read_text(), "diagnostic\n")

    def test_windows_installer_does_not_inherit_powershell7_module_path(self) -> None:
        # A daemon started from PowerShell 7 passed its PSModulePath to
        # Windows PowerShell 5.1, which then could not find Get-FileHash and
        # the auto-update install died on the owner's Windows PC (2026-10-02).
        env = agentcat.windows_powershell_env(
            {"PSModulePath": r"C:\Program Files\PowerShell\7\Modules", "Path": "x", "PsModulePath": "y"}
        )
        self.assertEqual(env, {"Path": "x"})

        install_dir = agentcat.agentcat_connectors_dir()
        install_dir.mkdir(parents=True)
        (install_dir / "install.ps1").write_text("trusted", encoding="utf-8")
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs)
            return type("Proc", (), {"pid": 1})()

        with patch.object(agentcat, "IS_WINDOWS", True), \
                patch.object(agentcat, "CREATE_NO_WINDOW", 0), \
                patch.dict(agentcat.os.environ, {"PSModulePath": r"C:\Program Files\PowerShell\7\Modules",
                                                   "AGENTCAT_PYTHON": "stale-python.exe"}), \
                patch.object(agentcat.sys, "executable", r"C:\Users\아트 심\.agentcat\python\3.13.16\python.exe"), \
                patch.object(agentcat, "current_connector_repo_dir", return_value=install_dir), \
                patch.object(agentcat.subprocess, "Popen", side_effect=fake_popen):
            agentcat.start_auto_update_install("99.0.0")

        self.assertFalse(any(key.upper() == "PSMODULEPATH" for key in captured["env"]))
        self.assertNotIn("start_new_session", captured)
        self.assertEqual(captured["env"]["AGENTCAT_PYTHON"],
                         r"C:\Users\아트 심\.agentcat\python\3.13.16\python.exe")

    def test_public_update_manifest_requires_release_url_and_digest(self) -> None:
        manifest = {
            "version": "26.34.6",
            "contractVersion": 1,
            "archiveUrl": "https://github.com/yong076/agentcat-connectors/releases/download/v26.34.6/agentcat-connectors-v26.34.6.zip",
            "sha256": "a" * 64,
        }
        self.assertEqual(agentcat.validate_public_connector_manifest(manifest)["version"], "26.34.6")
        manifest["archiveUrl"] = "https://evil.invalid/connector.zip"
        with self.assertRaises(ValueError):
            agentcat.validate_public_connector_manifest(manifest)

    def test_sanitize_payload_redacts_path_and_secret_values(self) -> None:
        sanitized = agentcat.sanitize_payload(
            {
                "note": "/Users/alice/Projects/secret-repo/file.py",
                "label": "deploy",
                "token": "sk-ant-api03-abcdefgh12345678",
                "level": "high",
                "version": "26.26.0",
                "generatedAt": "2026-05-01T00:00:00Z",
            }
        )
        self.assertEqual(sanitized["note"], "[redacted]")
        self.assertEqual(sanitized["token"], "[redacted]")
        self.assertEqual(sanitized["label"], "deploy")
        self.assertEqual(sanitized["level"], "high")
        self.assertEqual(sanitized["version"], "26.26.0")
        self.assertEqual(sanitized["generatedAt"], "2026-05-01T00:00:00Z")

    def test_sanitize_payload_redacts_command_and_args_keys(self) -> None:
        sanitized = agentcat.sanitize_payload(
            {
                "command": "rm -rf /tmp/x",
                "description": "private description",
                "title": "private title",
                "args": ["--secret", "value"],
                "text": "free text body",
                "context_window": {"context_window_size": 1000000},
            }
        )
        self.assertEqual(sanitized["command"], "[redacted]")
        self.assertEqual(sanitized["description"], "[redacted]")
        self.assertEqual(sanitized["title"], "[redacted]")
        self.assertEqual(sanitized["args"], "[redacted]")
        self.assertEqual(sanitized["text"], "[redacted]")
        # context_window must survive — it is legitimate usage metadata.
        self.assertEqual(sanitized["context_window"]["context_window_size"], 1000000)

    def test_sanitize_payload_redacts_compound_prompt_keys_keeps_metric_keys(self) -> None:
        # Compound prompt-bearing keys redact via a whole-token match (not just
        # the bare key); numeric metadata that merely contains a sensitive token
        # survives (a count/size is not the content).
        sanitized = agentcat.sanitize_payload(
            {
                "user_message": "hello there",
                "assistant_message": "hi back",
                "system_prompt": "you are a helpful assistant",
                "message_count": 12,
                "command_count": 3,
                "path_segments": 4,
                "content_length": 900,
            }
        )
        self.assertEqual(sanitized["user_message"], "[redacted]")
        self.assertEqual(sanitized["assistant_message"], "[redacted]")
        self.assertEqual(sanitized["system_prompt"], "[redacted]")
        self.assertEqual(sanitized["message_count"], 12)
        self.assertEqual(sanitized["command_count"], 3)
        self.assertEqual(sanitized["path_segments"], 4)
        self.assertEqual(sanitized["content_length"], 900)

    @unittest.skipIf(agentcat.IS_WINDOWS, "POSIX file permissions only")
    def test_ensure_dirs_tightens_permissions(self) -> None:
        import os as _os
        import stat as _stat

        agentcat.init_db()
        agentcat.store_event("claude", "test", "ping", {"ok": True})

        home_mode = _stat.S_IMODE(_os.stat(agentcat.AGENTCAT_HOME).st_mode)
        self.assertEqual(home_mode, 0o700)
        db_mode = _stat.S_IMODE(_os.stat(agentcat.EVENTS_DB).st_mode)
        self.assertEqual(db_mode, 0o600)

        agentcat.write_json_atomic(agentcat.LATEST_SNAPSHOT, {"ok": True})
        snap_mode = _stat.S_IMODE(_os.stat(agentcat.LATEST_SNAPSHOT).st_mode)
        self.assertEqual(snap_mode, 0o600)

    def test_write_json_atomic_concurrent_writers_do_not_share_tmp_path(self) -> None:
        target = agentcat.AGENTCAT_HOME / "latest-snapshot.json"
        errors = []

        def writer(worker: int) -> None:
            try:
                for index in range(25):
                    agentcat.write_json_atomic(target, {"worker": worker, "index": index})
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(worker,)) for worker in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("worker", payload)
        self.assertIn("index", payload)


class InsightsIntegrationTests(unittest.TestCase):
    """Slice C — build_snapshot() includes insights, schema is v3."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = agentcat.HOME
        self.old_agentcat_home = agentcat.AGENTCAT_HOME
        self.old_events_db = agentcat.EVENTS_DB
        self.old_latest = agentcat.LATEST_SNAPSHOT
        agentcat.HOME = self.root
        agentcat.AGENTCAT_HOME = self.root / ".agentcat"
        agentcat.EVENTS_DB = agentcat.AGENTCAT_HOME / "events.sqlite"
        agentcat.LATEST_SNAPSHOT = agentcat.AGENTCAT_HOME / "latest-snapshot.json"
        # Every other path (Antigravity trajectories, telemetry logs, CLI
        # homes) must point at the sandbox too, or the developer's real
        # usage leaks into the snapshot (R10).
        self.sandbox_paths = redirect_module_paths(agentcat, self.root, self.root / ".agentcat")

    def tearDown(self) -> None:
        restore_module_paths(agentcat, self.sandbox_paths)
        agentcat.HOME = self.old_home
        agentcat.AGENTCAT_HOME = self.old_agentcat_home
        agentcat.EVENTS_DB = self.old_events_db
        agentcat.LATEST_SNAPSHOT = self.old_latest
        self.tmp.cleanup()

    def _stub_providers(self, providers_dict):
        patches = []
        for name, data in providers_dict.items():
            p = patch.object(agentcat, f"{name}_snapshot", return_value=data)
            patches.append(p)
            p.start()
        return patches

    def _stop(self, patches):
        for p in patches:
            p.stop()

    def test_build_snapshot_schema_version_is_4(self) -> None:
        patches = self._stub_providers({
            "codex": {"status": "ok", "tokens": {}, "models": {}},
            "claude": {"status": "ok", "tokens": {}, "models": {}},
            "gemini": {"status": "ok", "tokens": {}, "models": {}},
            "opencode": {"status": "not_found"},
            "copilot": {"status": "not_found"},
        })
        try:
            with patch.object(agentcat, "terminal_activity_snapshot", return_value={"status": "ok"}):
                snap = agentcat.build_snapshot()
            self.assertEqual(snap["schemaVersion"], 4)
        finally:
            self._stop(patches)

    def test_build_snapshot_includes_insights_object(self) -> None:
        patches = self._stub_providers({
            "codex": {"status": "ok", "tokens": {}, "models": {}},
            "claude": {
                "status": "ok",
                "tokens": {"inputTokens": 1_000_000},
                "models": {"claude-opus-4-7": {"week": {
                    "inputTokens": 1_000_000, "outputTokens": 0,
                    "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            },
            "gemini": {"status": "ok", "tokens": {}, "models": {}},
            "opencode": {"status": "not_found"},
            "copilot": {"status": "not_found"},
        })
        try:
            with patch.object(agentcat, "terminal_activity_snapshot", return_value={"status": "ok"}):
                snap = agentcat.build_snapshot()
            self.assertIn("insights", snap)
            self.assertEqual(snap["insights"]["status"], "ok")
            self.assertGreater(snap["insights"]["summary"]["total_tokens"], 0)
            self.assertEqual(snap["insights"]["summary"]["top_provider"], "claude")
        finally:
            self._stop(patches)

    def test_insights_status_error_caught_not_raised(self) -> None:
        patches = self._stub_providers({
            "codex": {"status": "ok", "tokens": {}, "models": {}},
            "claude": {"status": "ok", "tokens": {}, "models": {}},
            "gemini": {"status": "ok", "tokens": {}, "models": {}},
            "opencode": {"status": "not_found"},
            "copilot": {"status": "not_found"},
        })
        try:
            with patch.object(agentcat, "terminal_activity_snapshot", return_value={"status": "ok"}), \
                 patch.object(agentcat, "derive_insights", side_effect=RuntimeError("kaboom")):
                snap = agentcat.build_snapshot()
            self.assertEqual(snap["insights"]["status"], "error")
            self.assertIn("kaboom", snap["insights"]["error"])
        finally:
            self._stop(patches)

    def test_build_snapshot_includes_pricing_block(self) -> None:
        patches = self._stub_providers({
            "codex": {"status": "ok", "tokens": {}, "models": {}},
            "claude": {"status": "ok", "tokens": {}, "models": {}},
            "gemini": {"status": "ok", "tokens": {}, "models": {}},
            "opencode": {"status": "not_found"},
            "copilot": {"status": "not_found"},
        })
        try:
            with patch.object(agentcat, "terminal_activity_snapshot", return_value={"status": "ok"}):
                snap = agentcat.build_snapshot()
            # No pricing cache in the temp AGENTCAT_HOME -> bundled fallback.
            self.assertEqual(snap["pricing"], {"source": "bundled", "fetchedAt": None})
        finally:
            self._stop(patches)


class InsightsTests(unittest.TestCase):
    """Slice B — derive_insights() port of Swift AgentInsights.derive()."""

    def setUp(self) -> None:
        # Hermetic pricing: ignore any real ~/.agentcat/pricing-cache.json so
        # bundled MODEL_PRICING rates drive the cost assertions below.
        self.pricing_tmp = tempfile.TemporaryDirectory()
        self._pricing_cache_patch = patch.object(
            agentcat,
            "pricing_cache_file",
            return_value=Path(self.pricing_tmp.name) / "pricing-cache.json",
        )
        self._pricing_cache_patch.start()
        agentcat._PRICING_TABLE_MEMO = None

    def tearDown(self) -> None:
        self._pricing_cache_patch.stop()
        agentcat._PRICING_TABLE_MEMO = None
        self.pricing_tmp.cleanup()

    def _snapshot(self, **providers) -> dict:
        return {"providers": providers}

    def test_handles_empty_snapshot(self) -> None:
        result = agentcat.derive_insights(self._snapshot(), period="week")
        self.assertEqual(result["summary"]["total_tokens"], 0)
        self.assertEqual(result["summary"]["estimated_cost_usd"], 0.0)
        self.assertEqual(result["providers"], [])
        self.assertEqual(result["models"], [])
        self.assertEqual(result["findings"], [])

    def test_splits_cache_tokens_correctly(self) -> None:
        # Q1 fix verification: when cache tokens dominate, cost is much
        # lower than if we'd lumped them as input. Same model, same total
        # token count → two scenarios.
        s_all_input = self._snapshot(claude={
            "tokens": {"inputTokens": 4_000_000},
            "models": {
                "claude-opus-4-7": {
                    "week": {"inputTokens": 4_000_000, "outputTokens": 0,
                              "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}
                }
            },
        })
        s_mostly_cache = self._snapshot(claude={
            "tokens": {"cacheReadInputTokens": 3_900_000, "inputTokens": 100_000},
            "models": {
                "claude-opus-4-7": {
                    "week": {"inputTokens": 100_000, "outputTokens": 0,
                              "cacheReadInputTokens": 3_900_000, "cacheCreationInputTokens": 0}
                }
            },
        })
        r1 = agentcat.derive_insights(s_all_input, period="week")
        r2 = agentcat.derive_insights(s_mostly_cache, period="week")
        # Same total tokens, but cache-heavy should be at least 5x cheaper.
        self.assertGreater(r1["summary"]["estimated_cost_usd"], 0)
        self.assertGreater(r2["summary"]["estimated_cost_usd"], 0)
        self.assertGreater(
            r1["summary"]["estimated_cost_usd"],
            r2["summary"]["estimated_cost_usd"] * 5,
        )

    def test_emits_pricing_missing_for_unknown_model(self) -> None:
        s = self._snapshot(unknown_provider={
            "tokens": {"inputTokens": 1000},
            "models": {
                "my-totally-unknown-model": {
                    "week": {"inputTokens": 1000, "outputTokens": 0,
                              "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}
                }
            },
        })
        r = agentcat.derive_insights(s, period="week")
        finding_ids = [f["id"] for f in r["findings"]]
        self.assertTrue(any(fid.startswith("pricing_missing:") for fid in finding_ids))

    def test_sums_across_providers(self) -> None:
        s = self._snapshot(
            claude={
                "tokens": {"inputTokens": 1_000_000},
                "models": {"claude-opus-4-7": {"week": {
                    "inputTokens": 1_000_000, "outputTokens": 0,
                    "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            },
            codex={
                "tokens": {"inputTokens": 500_000},
                "models": {"gpt-5": {"week": {
                    "inputTokens": 500_000, "outputTokens": 0,
                    "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            },
        )
        r = agentcat.derive_insights(s, period="week")
        kinds = {p["kind"] for p in r["providers"]}
        self.assertEqual(kinds, {"claude", "codex"})
        self.assertEqual(r["summary"]["total_tokens"], 1_500_000)

    def test_includes_integer_period_model_buckets(self) -> None:
        s = self._snapshot(
            gemini={
                "tokens": {"inputTokens": 2_000_000, "cacheReadInputTokens": 1_000_000},
                "models": {
                    "gemini-3-flash-preview": {
                        "inputTokens": 2_000_000,
                        "cacheReadInputTokens": 1_000_000,
                        "outputTokens": 10_000,
                        "thoughtTokens": 5_000,
                        "week": 3_015_000,
                        "all": 3_015_000,
                    }
                },
                "limits": {
                    "quotas": [
                        {
                            "id": "gemini:gemini-3-flash-preview",
                            "remainingPercent": 95.3,
                            "usedPercent": 4.7,
                        }
                    ]
                },
            }
        )

        r = agentcat.derive_insights(s, period="week")

        self.assertEqual(r["providers"][0]["kind"], "gemini")
        self.assertEqual(r["providers"][0]["tokens"], 3_015_000)
        self.assertEqual(r["models"][0]["name"], "gemini-3-flash-preview")
        self.assertEqual(r["models"][0]["tokens"], 3_015_000)
        self.assertEqual(r["summary"]["top_provider"], "gemini")
        self.assertEqual(r["summary"]["top_model"], "gemini-3-flash-preview")
        self.assertEqual(r["pricing_status"], "ok")

    def test_top_model_and_provider_picked(self) -> None:
        s = self._snapshot(
            small={
                "tokens": {"inputTokens": 100_000},
                "models": {"gpt-5-mini": {"week": {
                    "inputTokens": 100_000, "outputTokens": 0,
                    "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            },
            big={
                "tokens": {"inputTokens": 5_000_000},
                "models": {"claude-opus-4-7": {"week": {
                    "inputTokens": 5_000_000, "outputTokens": 0,
                    "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            },
        )
        r = agentcat.derive_insights(s, period="week")
        self.assertEqual(r["summary"]["top_provider"], "big")
        self.assertEqual(r["summary"]["top_model"], "claude-opus-4-7")

    def test_high_weekly_usage_finding(self) -> None:
        s = self._snapshot(claude={
            "tokens": {"inputTokens": 1000},
            "models": {"claude-opus-4-7": {"week": {
                "inputTokens": 1000, "outputTokens": 0,
                "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}},
            "limits": {"weeklyUsedPercent": 96},
        })
        r = agentcat.derive_insights(s, period="week")
        high = [f for f in r["findings"] if f["id"].startswith("high_weekly_usage:")]
        self.assertEqual(len(high), 1)
        self.assertEqual(high[0]["severity"], "high")  # ≥95 = high


class PricingTests(unittest.TestCase):
    """Slice A — split-bucket pricing module."""

    def setUp(self) -> None:
        # Hermetic pricing: ignore any real ~/.agentcat/pricing-cache.json so
        # bundled MODEL_PRICING rates drive the cost assertions below.
        self.pricing_tmp = tempfile.TemporaryDirectory()
        self._pricing_cache_patch = patch.object(
            agentcat,
            "pricing_cache_file",
            return_value=Path(self.pricing_tmp.name) / "pricing-cache.json",
        )
        self._pricing_cache_patch.start()
        agentcat._PRICING_TABLE_MEMO = None

    def tearDown(self) -> None:
        self._pricing_cache_patch.stop()
        agentcat._PRICING_TABLE_MEMO = None
        self.pricing_tmp.cleanup()

    def test_known_model_returns_split_cost(self) -> None:
        cost = agentcat.estimate_cost(
            "claude-opus-4-7",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        self.assertIsInstance(cost, dict)
        for k in ("input", "output", "cache_read", "cache_write", "total"):
            self.assertIn(k, cost)
        self.assertAlmostEqual(
            cost["total"],
            cost["input"] + cost["output"] + cost["cache_read"] + cost["cache_write"],
            places=4,
        )

    def test_claude_fable_pricing_is_bundled_fallback(self) -> None:
        cost = agentcat.estimate_cost(
            "claude-fable-5",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        self.assertEqual(cost["input"], 10.0)
        self.assertEqual(cost["output"], 50.0)
        self.assertEqual(cost["cache_read"], 1.0)
        self.assertEqual(cost["cache_write"], 12.5)
        self.assertEqual(cost["total"], 73.5)

    def test_gpt_5_6_current_rates_aliases_and_long_context(self) -> None:
        promo_day = agentcat.active_pricing_overrides(agentcat.dt.date(2026, 10, 8))
        patcher = patch.object(agentcat, "active_pricing_overrides", return_value=promo_day)
        patcher.start()
        self.addCleanup(patcher.stop)
        expected = {
            # Sol: OpenAI's promotional rate through at least 2026-11-21.
            "gpt-5.6": (4.0, 20.0, 0.4, 5.0),
            "gpt-5.6-sol": (4.0, 20.0, 0.4, 5.0),
            "gpt-5.6-terra": (2.0, 12.0, 0.2, 2.5),
            "gpt-5.6-luna": (0.2, 1.2, 0.02, 0.25),
        }
        for model, rates in expected.items():
            with self.subTest(model=model):
                cost = agentcat.estimate_cost(
                    model,
                    input_tokens=1_000_000,
                    output_tokens=1_000_000,
                    cache_read_tokens=1_000_000,
                    cache_write_tokens=1_000_000,
                )
                self.assertEqual(cost["input"], rates[0])
                self.assertEqual(cost["output"], rates[1])
                self.assertEqual(cost["cache_read"], rates[2])
                self.assertEqual(cost["cache_write"], rates[3])

        below = agentcat.estimate_cost(
            "gpt-5.6-terra", 1_000_000, 1_000_000, 1_000_000, 1_000_000,
            context_tokens=272_000,
        )
        self.assertEqual(
            (below["input"], below["output"], below["cache_read"], below["cache_write"]),
            expected["gpt-5.6-terra"],
        )
        above = agentcat.estimate_cost(
            "gpt-5.6-terra", 1_000_000, 1_000_000, 1_000_000, 1_000_000,
            context_tokens=272_001,
        )
        self.assertEqual(
            (above["input"], above["output"], above["cache_read"], above["cache_write"]),
            (4.0, 18.0, 0.4, 5.0),
        )

    # Official list prices per 1M tokens (input, output, cache read, cache
    # write), checked on the providers' pricing pages on 2026-10-08. These are
    # the rates a user sees whenever the LiteLLM cache is cold (issue #17).
    OFFICIAL_LIST_PRICES = {
        "claude-opus-4-5": (5.0, 25.0, 0.5, 6.25),
        "claude-opus-4-6": (5.0, 25.0, 0.5, 6.25),
        "claude-opus-4-7": (5.0, 25.0, 0.5, 6.25),
        "claude-haiku-4-5": (1.0, 5.0, 0.1, 1.25),
        "claude-sonnet-4-6": (3.0, 15.0, 0.3, 3.75),
        "gpt-5.5": (5.0, 30.0, 0.5, 5.0),
        "o3": (2.0, 8.0, 0.5, 2.0),
        "o3-mini": (1.1, 4.4, 0.55, 1.1),
        "o4-mini": (1.1, 4.4, 0.275, 1.1),
        "gemini-2.5-pro": (1.25, 10.0, 0.125, 1.25),
        "gemini-2.5-flash": (0.3, 2.5, 0.03, 0.3),
        "gemini-3-flash-preview": (0.5, 3.0, 0.05, 0.5),
        "gemini-2.5-flash-lite": (0.1, 0.4, 0.01, 0.1),
        "gpt-5-nano": (0.05, 0.4, 0.005, 0.05),
        "gpt-5.4": (2.5, 15.0, 0.25, 2.5),
        "gpt-5.4-mini": (0.75, 4.5, 0.075, 0.75),
        "gpt-5.5-pro": (30.0, 180.0, 0.0, 30.0),
        "o3-pro": (20.0, 80.0, 0.0, 20.0),
        "claude-fable-5-1": (10.0, 50.0, 0.25, 12.5),
        "claude-mythos-5-1": (10.0, 50.0, 0.25, 12.5),
    }

    def test_variant_ids_never_borrow_the_base_row(self) -> None:
        table = agentcat.MODEL_PRICING
        # A point release or -pro/-nano/-lite/-mini variant is never priced as
        # its base model; with no row of its own it is unknown (None).
        for model in ("gpt-5.3", "gpt-5.7-codex", "gpt-5-pro", "o4-mini-pro", "gemini-2.5-pro-lite", "claude-haiku-4-5-nano"):
            with self.subTest(model=model):
                self.assertIsNone(agentcat._lookup_pricing(model, table))
        # Ordinary suffixes still resolve to the base row.
        self.assertIs(agentcat._lookup_pricing("gpt-5.5-codex", table), table["gpt-5.5"])
        self.assertIs(agentcat._lookup_pricing("claude-opus-4-7-1m", table), table["claude-opus-4-7"])
        self.assertIs(agentcat._lookup_pricing("o4-mini-high", table), table["o4-mini"])
        self.assertIs(agentcat._lookup_pricing("gpt-5.4-mini-codex", table), table["gpt-5.4-mini"])
        self.assertIs(agentcat._lookup_pricing("gemini-2.5-flash-lite-preview", table), table["gemini-2.5-flash-lite"])

    def test_sol_promotion_ends_after_its_last_day(self) -> None:
        during = agentcat.active_pricing_overrides(agentcat.dt.date(2026, 11, 21))
        after = agentcat.active_pricing_overrides(agentcat.dt.date(2026, 11, 22))
        self.assertEqual(during["gpt-5.6-sol"]["input"], 4.0)
        self.assertEqual(during["gpt-5.6"]["output"], 20.0)
        self.assertNotIn("gpt-5.6-sol", after)
        self.assertIn("gpt-5.6-terra", after)
        # After the promotion a cold cache falls back to the bundled list rate,
        # and a warm feed is no longer overridden.
        with patch.object(agentcat, "active_pricing_overrides", return_value=after):
            agentcat._PRICING_TABLE_MEMO = None
            self.assertEqual(agentcat.estimate_cost("gpt-5.6-sol", 1_000_000, 0, 0, 0)["input"], 5.0)
        agentcat._PRICING_TABLE_MEMO = None

    def test_cold_cache_uses_official_list_prices(self) -> None:
        self.assertFalse(agentcat.pricing_cache_file().exists())
        self.assertEqual(agentcat.merged_pricing_table()[1]["source"], "bundled")
        for model, rates in self.OFFICIAL_LIST_PRICES.items():
            with self.subTest(model=model):
                cost = agentcat.estimate_cost(model, 1_000_000, 1_000_000, 1_000_000, 1_000_000)
                self.assertEqual(
                    tuple(round(cost[key], 6) for key in ("input", "output", "cache_read", "cache_write")),
                    rates,
                )
        # Dated and suffixed ids resolve to the same rows.
        self.assertEqual(agentcat.estimate_cost("claude-opus-4-7-20260415", 1_000_000, 0, 0, 0)["input"], 5.0)
        self.assertEqual(agentcat.estimate_cost("claude-haiku-4-5-20251001", 0, 1_000_000, 0, 0)["output"], 5.0)
        self.assertEqual(agentcat.estimate_cost("gpt-5.5-codex", 0, 1_000_000, 0, 0)["output"], 30.0)

    def test_cold_cache_long_context_tiers(self) -> None:
        def rates(model, context):
            cost = agentcat.estimate_cost(model, 1_000_000, 1_000_000, 1_000_000, 1_000_000, context_tokens=context)
            return tuple(round(cost[key], 6) for key in ("input", "output", "cache_read", "cache_write"))

        self.assertEqual(rates("gpt-5.5", 272_000), (5.0, 30.0, 0.5, 5.0))
        self.assertEqual(rates("gpt-5.5", 272_001), (10.0, 45.0, 1.0, 10.0))
        self.assertEqual(rates("gemini-2.5-pro", 200_000), (1.25, 10.0, 0.125, 1.25))
        self.assertEqual(rates("gemini-2.5-pro", 200_001), (2.5, 15.0, 0.25, 2.5))

    def test_bundled_rows_match_checked_in_feed_snapshot(self) -> None:
        """Fail when a bundled row drifts from the dated feed snapshot.

        The fixture is a subset of the public LiteLLM feed whose rows were
        checked against the providers' pricing pages. When prices change,
        refresh the fixture and the bundled row together.
        """
        fixture = REPO_ROOT / "tests" / "fixtures" / "pricing" / "litellm-subset-2026-10-08.json"
        feed = agentcat.litellm_price_table(json.loads(fixture.read_text(encoding="utf-8")))
        feed_key = {"gemini-3-flash": "gemini-3-flash-preview"}
        unchecked = {"gpt-5.5-mini", "gemini-3-pro"}  # not on any current price list
        # Sol's bundled row is the list rate; on the fixture's date OpenAI bills
        # the promotional rate, which is what the feed carries.
        rows = dict(agentcat.MODEL_PRICING)
        rows.update(agentcat.active_pricing_overrides(agentcat.dt.date(2026, 10, 8)))
        self.assertEqual(
            set(rows) - unchecked,
            {key for key in rows if feed_key.get(key, key) in feed},
        )
        buckets = ("input", "output", "cache_read", "cache_write")
        for model, bundled in rows.items():
            if model in unchecked:
                continue
            with self.subTest(model=model):
                expected = feed[feed_key.get(model, model)]
                base = agentcat._tier_rates(bundled, None)
                feed_base = agentcat._tier_rates(expected, None)
                for bucket in buckets:
                    self.assertAlmostEqual(base[bucket], feed_base[bucket], places=6, msg=bucket)
                for bundled_tier in bundled.get("tiers") or []:
                    # The feed's "above_272k" threshold is 272_000; the bundled
                    # rows use the first token past it.
                    self.assertTrue(any(
                        abs(tier["threshold"] - bundled_tier["threshold"]) <= 1
                        for tier in expected.get("tiers") or []
                    ), bundled_tier)
                    ours = agentcat._tier_rates(bundled, bundled_tier["threshold"])
                    theirs = agentcat._tier_rates(expected, bundled_tier["threshold"])
                    for bucket in buckets:
                        if bucket == "cache_write" and "cache_write" not in expected:
                            # No write premium (Gemini, OpenAI): the bundled
                            # tier uses its input rate, as the base row does.
                            continue
                        self.assertAlmostEqual(ours[bucket], theirs[bucket], places=6, msg=bucket)

    def test_cache_read_is_cheaper_than_input(self) -> None:
        cost = agentcat.estimate_cost(
            "claude-opus-4-7",
            input_tokens=1_000_000, output_tokens=0,
            cache_read_tokens=1_000_000, cache_write_tokens=0,
        )
        # The Q1 fix: cache reads must price much cheaper than fresh input.
        self.assertLess(cost["cache_read"], cost["input"])
        self.assertLess(cost["cache_read"] * 5, cost["input"])

    def test_unknown_model_returns_none(self) -> None:
        cost = agentcat.estimate_cost(
            "totally-made-up-model-99",
            input_tokens=1_000_000, output_tokens=1_000_000,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        self.assertIsNone(cost)

    def test_model_alias_normalization(self) -> None:
        cost_a = agentcat.estimate_cost(
            "claude-opus-4-7-20260101",
            input_tokens=1_000_000, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        cost_b = agentcat.estimate_cost(
            "claude-opus-4-7",
            input_tokens=1_000_000, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        self.assertIsNotNone(cost_a)
        self.assertEqual(cost_a["input"], cost_b["input"])

    def test_zero_tokens_returns_zero_not_none(self) -> None:
        cost = agentcat.estimate_cost(
            "claude-opus-4-7",
            input_tokens=0, output_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
        )
        self.assertEqual(cost["total"], 0.0)


class PricingFeedTests(unittest.TestCase):
    """LiteLLM pricing feed — conversion, tiers, merge precedence, fallback."""

    # Small offline stand-in for model_prices_and_context_window.json. Key
    # names verified against a live sample during development; tests never
    # touch the network.
    LITELLM_FIXTURE = {
        "sample_spec": {
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
        },
        "gpt-test": {
            "input_cost_per_token": 2e-06,
            "output_cost_per_token": 8e-06,
            "cache_read_input_token_cost": 5e-07,
            "mode": "chat",
        },
        "anthropic/claude-test": {
            "input_cost_per_token": 3e-06,
            "output_cost_per_token": 1.5e-05,
            "cache_read_input_token_cost": 3e-07,
            "cache_creation_input_token_cost": 3.75e-06,
            "input_cost_per_token_above_200k_tokens": 6e-06,
            "output_cost_per_token_above_200k_tokens": 2.25e-05,
            "cache_read_input_token_cost_above_200k_tokens": 6e-07,
            "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
            "cache_creation_input_token_cost_above_1hr": 1e-05,
            "mode": "chat",
        },
        "text-embedding-test": {
            "input_cost_per_token": 1e-07,
            "output_cost_per_token": 0.0,
            "mode": "embedding",
        },
        "gpt-5": {
            "input_cost_per_token": 9e-06,
            "output_cost_per_token": 9e-05,
        },
    }

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.tmp.name) / "pricing-cache.json"
        self._cache_patch = patch.object(
            agentcat, "pricing_cache_file", return_value=self.cache_path
        )
        self._cache_patch.start()
        agentcat._PRICING_TABLE_MEMO = None

    def tearDown(self) -> None:
        self._cache_patch.stop()
        agentcat._PRICING_TABLE_MEMO = None
        self.tmp.cleanup()

    def _write_cache(self, fetched_at=None) -> dict:
        payload = {
            "fetchedAt": fetched_at or agentcat.now_iso(),
            "models": agentcat.litellm_price_table(self.LITELLM_FIXTURE),
        }
        agentcat.write_json_atomic(self.cache_path, payload)
        return payload

    def test_per_token_rates_convert_to_per_million(self) -> None:
        table = agentcat.litellm_price_table(self.LITELLM_FIXTURE)
        self.assertAlmostEqual(table["gpt-test"]["input"], 2.0)
        self.assertAlmostEqual(table["gpt-test"]["output"], 8.0)
        self.assertAlmostEqual(table["gpt-test"]["cache_read"], 0.5)
        self.assertNotIn("cache_write", table["gpt-test"])

    def test_tier_keys_parse_from_fixture(self) -> None:
        table = agentcat.litellm_price_table(self.LITELLM_FIXTURE)
        entry = table["anthropic/claude-test"]
        self.assertEqual(len(entry["tiers"]), 1)
        tier = entry["tiers"][0]
        self.assertEqual(tier["threshold"], 200_000)
        self.assertAlmostEqual(tier["input"], 6.0)
        self.assertAlmostEqual(tier["output"], 22.5)
        self.assertAlmostEqual(tier["cache_read"], 0.6)
        self.assertAlmostEqual(tier["cache_write"], 7.5)
        # The time-based "_above_1hr" cache TTL key must not become a tier:
        # 200k is the only threshold parsed from the fixture.
        self.assertEqual([t["threshold"] for t in entry["tiers"]], [200_000])
        # Provider-prefixed keys register their basename as an alias.
        self.assertEqual(table["claude-test"], entry)

    def test_skips_sample_spec_and_models_without_chat_rates(self) -> None:
        table = agentcat.litellm_price_table(self.LITELLM_FIXTURE)
        self.assertNotIn("sample_spec", table)
        self.assertNotIn("text-embedding-test", table)

    def test_no_cache_no_network_falls_back_to_bundled(self) -> None:
        with patch.object(agentcat, "_fetch_litellm_raw", side_effect=OSError("offline")):
            state = agentcat.refresh_litellm_pricing(force=True)
        self.assertEqual(state["status"], "error")
        self.assertFalse(self.cache_path.exists())
        _table, meta = agentcat.merged_pricing_table()
        self.assertEqual(meta, {"source": "bundled", "fetchedAt": None})
        cost = agentcat.estimate_cost("gpt-5", 1_000_000, 0, 0, 0)
        self.assertAlmostEqual(cost["input"], agentcat.MODEL_PRICING["gpt-5"]["input"])

    def test_merge_precedence_litellm_wins_and_bundled_fills_gaps(self) -> None:
        payload = self._write_cache()
        table, meta = agentcat.merged_pricing_table()
        self.assertEqual(meta["source"], "litellm")
        self.assertEqual(meta["fetchedAt"], payload["fetchedAt"])
        # LiteLLM rate overrides the stale bundled gpt-5 entry...
        self.assertAlmostEqual(table["gpt-5"]["input"], 9.0)
        self.assertAlmostEqual(
            agentcat.estimate_cost("gpt-5", 1_000_000, 0, 0, 0)["input"], 9.0
        )
        # ...while bundled stays for models LiteLLM lacks.
        self.assertAlmostEqual(
            table["claude-haiku-4-5"]["input"],
            agentcat.MODEL_PRICING["claude-haiku-4-5"]["input"],
        )

    def test_official_price_cut_overrides_stale_litellm_rates(self) -> None:
        payload = self._write_cache()
        payload["models"]["gpt-5.6-terra"] = {
            "input": 2.5,
            "output": 15.0,
            "cache_read": 0.25,
            "cache_write": 3.125,
        }
        payload["models"]["gpt-5.6-luna"] = {
            "input": 1.0,
            "output": 6.0,
            "cache_read": 0.1,
            "cache_write": 1.25,
        }
        agentcat.write_json_atomic(self.cache_path, payload)
        agentcat._PRICING_TABLE_MEMO = None

        table, meta = agentcat.merged_pricing_table()

        self.assertEqual(meta["source"], "litellm")
        self.assertEqual(table["gpt-5.6-terra"]["input"], 2.0)
        self.assertEqual(table["gpt-5.6-terra"]["output"], 12.0)
        self.assertEqual(table["gpt-5.6-luna"]["input"], 0.2)
        self.assertEqual(table["gpt-5.6-luna"]["output"], 1.2)

    def test_fetch_failure_keeps_existing_cache(self) -> None:
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat().replace("+00:00", "Z")
        self._write_cache(fetched_at=stale)
        with patch.object(agentcat, "_fetch_litellm_raw", side_effect=OSError("offline")):
            state = agentcat.refresh_litellm_pricing()
        self.assertEqual(state["status"], "error")
        kept = agentcat.read_pricing_cache()
        self.assertEqual(kept["fetchedAt"], stale)
        _table, meta = agentcat.merged_pricing_table()
        self.assertEqual(meta["source"], "litellm")

    def test_fresh_cache_skips_fetch_within_24h(self) -> None:
        self._write_cache()
        with patch.object(agentcat, "_fetch_litellm_raw", side_effect=AssertionError("must not fetch")):
            state = agentcat.refresh_litellm_pricing()
        self.assertEqual(state["status"], "fresh")

    def test_stale_cache_refetches_and_rewrites(self) -> None:
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat().replace("+00:00", "Z")
        self._write_cache(fetched_at=stale)
        with patch.object(agentcat, "_fetch_litellm_raw", return_value=self.LITELLM_FIXTURE):
            state = agentcat.refresh_litellm_pricing()
        self.assertEqual(state["status"], "fetched")
        kept = agentcat.read_pricing_cache()
        self.assertNotEqual(kept["fetchedAt"], stale)
        self.assertIn("gpt-test", kept["models"])

    def test_tiered_rate_applies_only_with_context_tokens(self) -> None:
        self._write_cache()
        base = agentcat.estimate_cost("claude-test", 1_000_000, 1_000_000, 1_000_000, 1_000_000)
        self.assertAlmostEqual(base["input"], 3.0)
        self.assertAlmostEqual(base["output"], 15.0)
        self.assertAlmostEqual(base["cache_read"], 0.3)
        self.assertAlmostEqual(base["cache_write"], 3.75)
        tiered = agentcat.estimate_cost(
            "claude-test", 1_000_000, 1_000_000, 1_000_000, 1_000_000,
            context_tokens=250_000,
        )
        self.assertAlmostEqual(tiered["input"], 6.0)
        self.assertAlmostEqual(tiered["output"], 22.5)
        self.assertAlmostEqual(tiered["cache_read"], 0.6)
        self.assertAlmostEqual(tiered["cache_write"], 7.5)
        below = agentcat.estimate_cost(
            "claude-test", 1_000_000, 0, 0, 0, context_tokens=100_000
        )
        self.assertAlmostEqual(below["input"], 3.0)

    def test_missing_cache_rates_default_safely(self) -> None:
        self._write_cache()
        cost = agentcat.estimate_cost("gpt-test", 0, 0, 1_000_000, 1_000_000)
        self.assertAlmostEqual(cost["cache_read"], 0.5)
        # cache_write absent from the feed entry -> falls back to input rate.
        self.assertAlmostEqual(cost["cache_write"], 2.0)

    def test_pricing_feed_capability_and_status(self) -> None:
        self.assertIn("pricing.feed", agentcat.CONNECTOR_CAPABILITIES)
        self.assertEqual(
            agentcat.pricing_status_snapshot(),
            {"source": "bundled", "fetchedAt": None},
        )
        payload = self._write_cache()
        self.assertEqual(
            agentcat.pricing_status_snapshot(),
            {"source": "litellm", "fetchedAt": payload["fetchedAt"]},
        )


class AntigravityLiveLimitsTests(unittest.TestCase):
    def setUp(self) -> None:
        runner = patch.object(agentcat, "antigravity_keychain_run", return_value=agentcat.subprocess.CompletedProcess([], 44, b""))
        runner.start()
        self.addCleanup(runner.stop)
        cache = patch.object(agentcat, "_ANTIGRAVITY_KEYCHAIN_CACHE", None)
        cache.start()
        self.addCleanup(cache.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = {
            "ANTIGRAVITY_OAUTH_TOKEN": agentcat.ANTIGRAVITY_OAUTH_TOKEN,
            "ANTIGRAVITY_APP_OAUTH_TOKEN": agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN,
            "ANTIGRAVITY_CLIENT_CACHE": agentcat.ANTIGRAVITY_CLIENT_CACHE,
            "LIVE_LIMITS_CACHE": agentcat.LIVE_LIMITS_CACHE,
        }
        agentcat.ANTIGRAVITY_OAUTH_TOKEN = self.root / "antigravity-oauth-token"
        agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN = self.root / "jetski-standalone-oauth-token"
        agentcat.ANTIGRAVITY_CLIENT_CACHE = self.root / "antigravity-oauth-client.json"
        agentcat.LIVE_LIMITS_CACHE = self.root / "live-limits-cache.json"

    def tearDown(self) -> None:
        for name, value in self.saved.items():
            setattr(agentcat, name, value)
        self.tmp.cleanup()

    def _write_token(self, expiry: str = "2020-01-01T00:00:00+00:00") -> None:
        # Real antigravity-oauth-token shape: creds nested under "token".
        agentcat.ANTIGRAVITY_OAUTH_TOKEN.write_text(
            json.dumps(
                {
                    "token": {
                        "access_token": "old-expired",
                        "refresh_token": "rt-123",
                        "token_type": "Bearer",
                        "expiry": expiry,
                    },
                    "auth_method": "consumer",
                }
            ),
            encoding="utf-8",
        )

    def test_secret_regex_splits_back_to_back_secrets(self) -> None:
        # Two secrets concatenated with no separator (the real binary layout) must
        # still be recovered as two distinct matches, not one greedy blob.
        blob = b"noise GOCSPX-AAAAAAAAAAAAAAAAAAAAAAAAAAAAGOCSPX-BBBBBBBBBBBBBBBBBBBBBBBBBBBB noise"
        found = [m.decode() for m in agentcat.ANTIGRAVITY_OAUTH_CLIENT_SECRET_RE.findall(blob)]
        self.assertEqual(len(found), 2)
        self.assertTrue(all(s.startswith("GOCSPX-") for s in found))
        self.assertNotIn("GOCSPX", found[0][7:])  # no second marker swallowed

    def test_client_candidates_prefer_env_override(self) -> None:
        with patch.dict("os.environ", {
            "ANTIGRAVITY_OAUTH_CLIENT_ID": "envid.apps.googleusercontent.com",
            "ANTIGRAVITY_OAUTH_CLIENT_SECRET": "GOCSPX-envsecret",
        }):
            cands = agentcat.antigravity_oauth_client_candidates()
        self.assertEqual(cands, [("envid.apps.googleusercontent.com", "GOCSPX-envsecret")])

    def _write_app_token(self, expiry: str) -> None:
        agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN.write_text(
            json.dumps({"auth_method": "consumer", "token": {
                "access_token": "app-access", "refresh_token": "app-refresh",
                "token_type": "Bearer", "expiry": expiry,
            }}),
            encoding="utf-8",
        )

    def test_app_login_is_read_only_and_never_refreshed(self) -> None:
        # The Antigravity app owns ~/.gemini/jetski-standalone-oauth-token.
        # Refreshing it with agy's client is a grant the connector does not own
        # (rule R1); an expired one is reported, not fixed.
        agentcat.ANTIGRAVITY_CLIENT_CACHE.write_text(
            json.dumps({"client_id": "agy.apps.googleusercontent.com", "client_secret": "GOCSPX-agy"}),
            encoding="utf-8",
        )
        future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
        self._write_app_token(future)
        with patch.object(agentcat.urllib.request, "urlopen", side_effect=AssertionError("no refresh")):
            self.assertEqual(agentcat.antigravity_access_token(), "app-access")

        self._write_app_token("2020-01-01T00:00:00+00:00")
        before = agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN.read_bytes()
        with patch.object(agentcat.urllib.request, "urlopen", side_effect=AssertionError("no refresh")), \
            patch.object(agentcat, "refresh_antigravity_access_token", side_effect=AssertionError("no refresh")):
            self.assertIsNone(agentcat.antigravity_access_token())
            limits = agentcat.antigravity_live_limits(force=True)
            probed = agentcat.probe_antigravity()
        self.assertEqual(limits["reason"], "cli_login_expired")
        self.assertEqual(probed["reason"], "cli_login_expired")
        self.assertEqual(agentcat.ANTIGRAVITY_APP_OAUTH_TOKEN.read_bytes(), before)
        self.assertTrue(agentcat.ANTIGRAVITY_CLIENT_CACHE.exists())  # agy's client kept

    def test_refresh_tries_candidates_and_caches_winner(self) -> None:
        self._write_token()
        creds = agentcat.read_antigravity_oauth_credentials()
        self.assertIsNotNone(creds)

        good = ("goodid.apps.googleusercontent.com", "GOCSPX-good")
        bad = ("badid.apps.googleusercontent.com", "GOCSPX-bad")

        def fake_urlopen(req, timeout=0):
            body = req.data.decode()
            if "goodid" in body:
                return closing(io.BytesIO(json.dumps({"access_token": "fresh", "expires_in": 3600}).encode()))
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        with patch.object(agentcat, "antigravity_oauth_client_candidates", return_value=[bad, good]), \
             patch.object(agentcat.urllib.request, "urlopen", side_effect=fake_urlopen):
            updated = agentcat.refresh_antigravity_access_token(creds)

        self.assertEqual(updated["access_token"], "fresh")
        cached = json.loads(agentcat.ANTIGRAVITY_CLIENT_CACHE.read_text())
        self.assertEqual(cached["client_id"], "goodid.apps.googleusercontent.com")

    def test_live_limits_parses_quota_and_is_independent_of_gemini(self) -> None:
        self._write_token()
        tier = {"currentTier": {"id": "free-tier"}, "cloudaicompanionProject": "proj-123"}
        quota = {"buckets": [
            {"modelId": "gemini-3-pro", "remainingFraction": 0.5, "resetTime": "2026-07-07T00:00:00Z", "tokenType": "REQUESTS"},
            {"modelId": "gemini-3-flash", "remainingFraction": 1.0, "resetTime": "2026-07-07T00:00:00Z", "tokenType": "REQUESTS"},
        ]}
        with patch.object(agentcat, "antigravity_access_token", return_value="tok"), \
             patch.object(agentcat, "gemini_code_assist_post", side_effect=[tier, quota]):
            limits = agentcat.antigravity_live_limits(force=True)

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(len(limits["quotas"]), 2)
        # cache written under the antigravity key, not gemini's
        cache = json.loads(agentcat.LIVE_LIMITS_CACHE.read_text())
        self.assertIn("antigravity", cache)

    def test_live_limits_falls_back_when_project_missing(self) -> None:
        self._write_token()
        quota = {
            "buckets": [
                {
                    "modelId": "gemini-2.5-flash",
                    "remainingFraction": 0.75,
                    "resetTime": "2026-08-20T09:36:27Z",
                    "tokenType": "REQUESTS",
                }
            ]
        }

        def fake_post(method, payload, token):
            if method == "loadCodeAssist":
                return {"allowedTiers": [{"id": "standard-tier"}]}
            if method == "retrieveUserQuota":
                self.assertEqual(payload, {})
                return quota
            raise AssertionError(method)

        with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "", "GOOGLE_CLOUD_PROJECT_ID": ""}, clear=False), \
             patch.object(agentcat, "antigravity_access_token", return_value="tok"), \
             patch.object(agentcat, "gemini_code_assist_post", side_effect=fake_post):
            limits = agentcat.antigravity_live_limits(force=True)

        self.assertEqual(limits["status"], "auto")
        self.assertEqual(limits["quotas"][0]["remainingPercent"], 75.0)
        self.assertIsNone(limits.get("error"))

    def test_live_limits_empty_without_token(self) -> None:
        # No token file -> empty limits, no crash, no network.
        limits = agentcat.antigravity_live_limits(force=True)
        self.assertIn(limits["status"], {"not_configured", None})
        self.assertFalse(limits.get("quotas"))

    def test_serve_stale_preserves_fetch_time_and_throttles_reprobe(self) -> None:
        # Retry timing must not advance the last successful fetch timestamp.
        good = agentcat.empty_limits(status="auto")
        good["quotas"] = [{"id": "gemini:pro", "label": "Pro", "remainingPercent": 90.0, "usedPercent": 10.0}]
        agentcat.write_live_limits_cache("antigravity", good)
        before = agentcat.cached_live_limits("antigravity", agentcat.LIVE_LIMITS_MAX_AGE_SECONDS)
        self.assertIsNotNone(before)
        self.assertIsNone(before.get("liveError"))
        served = agentcat.serve_stale_live_limits("antigravity", before, RuntimeError("boom"))
        self.assertEqual(served["liveError"], "boom")
        self.assertTrue(served.get("quotas"))
        # The separate attempt timestamp throttles the next probe.
        after = agentcat.cached_live_limits("antigravity", agentcat.LIVE_LIMITS_MAX_AGE_SECONDS)
        self.assertIsNotNone(after)
        self.assertEqual(after.get("liveError"), "boom")

    def test_runtime_limits_antigravity_does_not_mirror_gemini(self) -> None:
        # Audit H2 (#45 regression): a blank antigravity probe must NOT relabel
        # gemini's quota as antigravity's.
        from unittest.mock import patch as _patch
        gem = agentcat.empty_limits(status="auto")
        gem["quotas"] = [{"id": "gemini:pro", "label": "Pro", "remainingPercent": 55.0, "usedPercent": 45.0}]
        empty = agentcat.empty_limits()
        agentcat.write_live_limits_cache("gemini", gem)
        with _patch.object(agentcat, "gemini_live_limits", return_value=gem), \
             _patch.object(agentcat, "antigravity_live_limits", return_value=agentcat.empty_limits()), \
             _patch.object(agentcat, "codex_live_limits", return_value=empty), \
             _patch.object(agentcat, "codex_runtime_limits", return_value=empty), \
             _patch.object(agentcat, "claude_live_limits", return_value=empty), \
             _patch.object(agentcat, "claude_runtime_limits", return_value=empty):
            limits = agentcat.runtime_limits(remote_quota=True)
        self.assertFalse(limits["antigravity"].get("quotas"))  # empty, not gemini's
        self.assertEqual(limits["gemini"].get("quotas"), gem["quotas"])

    def test_refresh_invalidates_stale_client_cache_and_rescans(self) -> None:
        # Audit M2: a cached OAuth client that no longer works (agy rotated it, or
        # the user re-logged in) must be dropped and the binary rescanned once,
        # instead of pinning a dead client forever.
        from unittest.mock import patch as _patch
        self._write_token()
        creds = agentcat.read_antigravity_oauth_credentials()
        agentcat.write_json_atomic(
            agentcat.ANTIGRAVITY_CLIENT_CACHE,
            {"client_id": "stale.apps.googleusercontent.com", "client_secret": "GOCSPX-stale"},
        )

        def fake_urlopen(req, timeout=0):
            if "good" in req.data.decode():
                return closing(io.BytesIO(json.dumps({"access_token": "fresh", "expires_in": 3600}).encode()))
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        calls = {"n": 0}

        def fake_candidates():
            calls["n"] += 1
            if calls["n"] == 1:
                return [("stale.apps.googleusercontent.com", "GOCSPX-stale")]
            return [("good.apps.googleusercontent.com", "GOCSPX-good")]

        with _patch.object(agentcat, "antigravity_oauth_client_candidates", side_effect=fake_candidates), \
             _patch.object(agentcat.urllib.request, "urlopen", side_effect=fake_urlopen):
            updated = agentcat.refresh_antigravity_access_token(creds)

        self.assertEqual(updated["access_token"], "fresh")
        self.assertEqual(calls["n"], 2)  # first pass failed → cache dropped → rescanned

    def test_runtime_limits_isolates_a_raising_provider(self) -> None:
        # Audit L3: one provider raising (e.g. a stat race on a deleted session file)
        # must not freeze the whole snapshot — it becomes an error entry while the
        # others still populate.
        from unittest.mock import patch as _p
        good = agentcat.empty_limits(status="auto")
        good["quotas"] = [{"id": "g", "label": "7d", "remainingPercent": 80.0, "usedPercent": 20.0}]
        empty = agentcat.empty_limits()

        agentcat.write_live_limits_cache("gemini", good)

        def boom() -> dict:
            raise RuntimeError("stat race on a deleted session file")

        with _p.object(agentcat, "codex_runtime_limits", side_effect=boom), \
             _p.object(agentcat, "codex_live_limits", return_value=empty), \
             _p.object(agentcat, "claude_runtime_limits", return_value=empty), \
             _p.object(agentcat, "claude_live_limits", return_value=empty), \
             _p.object(agentcat, "gemini_live_limits", return_value=good), \
             _p.object(agentcat, "antigravity_live_limits", return_value=empty):
            limits = agentcat.runtime_limits(remote_quota=True)

        self.assertEqual(limits["codex"]["status"], "error")  # isolated, did not raise
        self.assertEqual(limits["gemini"]["quotas"], good["quotas"])  # others unaffected

    def test_tilde_collapses_home_so_source_never_leaks_username(self) -> None:
        # Audit L5: limits.source (empty_limits / codex_runtime_limits) is run through
        # _tilde so the snapshot never carries an absolute /Users/<name>/… path.
        p = agentcat.HOME / ".agentcat" / "limits.json"
        rendered = agentcat._tilde(p)
        # Platform-agnostic (the separator is the OS's own): starts with ~, keeps the
        # leaf, and never contains the absolute home path (the username).
        self.assertTrue(rendered.startswith("~"))
        self.assertIn("limits.json", rendered)
        self.assertNotIn(str(agentcat.HOME), rendered)
        # A sibling dir must not be mangled.
        sibling = str(agentcat.HOME) + "-old"
        self.assertEqual(agentcat._tilde(sibling), sibling)


if __name__ == "__main__":
    unittest.main()
