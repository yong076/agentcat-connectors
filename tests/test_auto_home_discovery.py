"""Automatic tracking, dedup attribution, and probe/label integration."""
import datetime as dt
from contextlib import closing
import json
import os
import shutil
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_home_discovery import HomeDiscoveryTestCase, UUID_A, UUID_B, UUID_C, agentcat


class AutoHomeDiscoveryTests(HomeDiscoveryTestCase):
    def account(self, home, native):
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": native}}))

    def probe_row(self, provider, home, native):
        return {"provider": provider, "homeKey": agentcat.cli_probe.home_key(home), "accountID": native,
                "status": "ok", "fetchedAt": int(dt.datetime.now().timestamp()),
                "windows": [{"id": provider + ":7d", "usedPercent": 5, "remainingPercent": 95,
                             "windowDurationMins": 10080}]}

    def launcher(self, name, provider, home):
        directory = agentcat.HOME / ".local/bin"
        directory.mkdir(parents=True, exist_ok=True)
        var = agentcat.PROVIDER_HOME_SPECS[provider]["envVar"]
        path = directory / name
        path.write_text(f'#!/bin/sh\nexport {var}="{home}"\nexec {provider} "$@"\n')
        path.chmod(0o700)

    def test_auto_candidate_cap_never_limits_explicit_homes(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                homes = [agentcat.HOME / f"{provider}-adopted-{i:02d}" for i in range(33)]
                for i, home in enumerate(homes):
                    sid = f"00000000-0000-4000-8000-{i:012d}"
                    if provider == "codex":
                        self._codex_session(home, sid)
                    else:
                        self._claude_journal(home, sid)
                agentcat.write_agentcat_settings({"homes": {provider: {"adopted": [str(h) for h in homes]}}})
                self.assertTrue(set(homes).issubset(agentcat.tracked_provider_homes(provider)))
                result = (agentcat.codex_sessions_snapshot(force_rebuild=True) if provider == "codex"
                          else agentcat.claude_snapshot())
                self.assertEqual(result["tokens"]["all"], 33 * (200 if provider == "codex" else 30))

    def test_global_deadline_preserves_last_good_discovery(self):
        home = agentcat.HOME / "last-good"
        self._codex_session(home, UUID_A)
        previous = agentcat._discover_provider_homes(force=True)
        clock = [100.0]
        deadlines = []
        signatures = agentcat.home_signatures

        class InlineFS(signatures.LocalFS):
            now = staticmethod(lambda: clock[0])
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        def classify(path, **kwargs):
            deadlines.append(kwargs["deadline"])
            clock[0] += 0.1
            return {"kind": "provider", "provider": "codex", "layouts": ["codex"],
                    "score": 6, "evidence": [], "identity": {}}

        rows = [{"path": agentcat.HOME / f"candidate-{i}", "sources": ["auto"], "launchers": []}
                for i in range(100)]
        for row in rows:
            (row["path"] / "sessions").mkdir(parents=True)  # a layout, so each one is classified
        with patch.object(agentcat.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 0.35), \
             patch.object(signatures, "BoundedFS", InlineFS, create=True), \
             patch.object(signatures, "collect_candidates", return_value=rows), \
             patch.object(signatures, "classify_home", side_effect=classify), \
             patch.object(signatures, "session_inventory", return_value={"sessions": set(), "paths": {}, "partial": False,
                          "stats": {"files": 0, "newestMtime": None, "capped": False}}):
            result = agentcat._discover_provider_homes(force=True)
        self.assertLessEqual(len(deadlines), 4)
        self.assertTrue(all(d == 100.35 for d in deadlines), deadlines)
        self.assertEqual(result, previous)
        self.assertFalse(agentcat._HOME_CANDIDATES_COMPLETE)

    def test_auto_candidate_cap_is_checked_before_classification(self):
        signatures = agentcat.home_signatures
        rows = []
        for i in range(100):
            path = agentcat.HOME / f"auto-{i:03d}"
            (path / "sessions").mkdir(parents=True)  # a layout, so the cap applies
            rows.append({"path": path, "sources": ["auto"], "launchers": []})
        with patch.object(signatures, "collect_candidates", return_value=rows), \
             patch.object(signatures, "classify_home", return_value={"kind": "provider", "provider": "codex",
                          "layouts": ["codex"], "score": 6, "evidence": [], "identity": {}}) as classify:
            agentcat._discover_provider_homes(force=True)
        self.assertLessEqual(classify.call_count, agentcat.HOME_DISCOVERY_MAX_CANDIDATES + 2)

    def test_timeout_keeps_last_good_homes_and_applies_new_explicit_choices(self):
        auto = agentcat.HOME / "last-good"
        self._codex_session(auto, UUID_A)
        agentcat._discover_provider_homes(force=True)
        adopted = agentcat.HOME / "new-explicit"
        self._codex_session(adopted, UUID_B)
        agentcat.write_agentcat_settings({"homes": {"codex": {
            "adopted": [str(adopted)], "excluded": [str(auto)]}}})
        with patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 0):
            candidates = agentcat._discover_provider_homes(force=True)["codex"]
        states = {c["path"]: c["state"] for c in candidates}
        self.assertEqual(states[auto], "excluded")
        self.assertEqual(states[adopted], "tracked")
        self.assertEqual(states[agentcat.HOME / ".codex"], "tracked")
        self.assertFalse(agentcat._HOME_CANDIDATES_COMPLETE)

    def test_sessions_of_another_tool_are_not_walked(self):
        # Three such homes took 10 s of a 15 s budget, so no scan ever finished.
        self._codex_session(agentcat.HOME / ".codex", UUID_A)
        self._codex_session(agentcat.HOME / ".grok", UUID_B)
        signatures = agentcat.home_signatures
        with patch.object(signatures, "bounded_session_inventory", wraps=signatures.bounded_session_inventory) as walk:
            candidates = {c["path"].name: c for c in agentcat._discover_provider_homes(force=True)["codex"]}
        self.assertEqual({call.args[0].name for call in walk.call_args_list}, {".codex"})
        self.assertEqual((candidates[".grok"]["state"], candidates[".grok"]["stats"]["files"]), ("foreign", 0))
        self.assertEqual(candidates[".codex"]["stats"]["files"], 1)

    def test_a_first_scan_that_ran_out_of_time_is_repeated_soon(self):
        auto = agentcat.HOME / ".codex-2"
        self._codex_session(auto, UUID_A)
        def paths(after):
            agentcat._HOME_CANDIDATES_AT -= after
            return {c["path"] for c in agentcat._discover_provider_homes()["codex"]}
        with patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 0):
            self.assertNotIn(auto, paths(after=0))
        too_early = patch.object(agentcat, "_scan_provider_homes", side_effect=AssertionError("too early"))
        with too_early:
            self.assertNotIn(auto, paths(after=agentcat.HOME_DISCOVERY_RETRY_SECONDS - 10))
        self.assertIn(auto, paths(after=10))
        # With a good scan to fall back on, the usual ten minutes apply.
        with patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 0):
            self.assertIn(auto, paths(after=agentcat.HOME_DISCOVERY_CACHE_TTL_SECONDS))
        with too_early:
            self.assertIn(auto, paths(after=agentcat.HOME_DISCOVERY_RETRY_SECONDS))

    def run_probes(self, claude=None, codex=None, orca=None, copilot=None):
        """One round of account checks; every CLI is a fake. Returns the rows an app sees."""
        unknown = lambda home, *_, **__: {"status": "error", "homeKey": agentcat.cli_probe.home_key(home), "windows": [], "fetchedAt": 0}
        with patch.object(agentcat.cli_probe, "probe_claude_home", side_effect=claude or unknown), \
             patch.object(agentcat.cli_probe, "probe_codex_home", side_effect=codex or unknown), \
             patch.object(agentcat.cli_probe, "probe_copilot", side_effect=copilot or (lambda: [])), \
             patch.object(agentcat, "_resolve_cli_binary", side_effect=lambda names, *_: "/fixture/gh" if names == ("gh",) and copilot else None), \
             patch.object(agentcat, "ORCA_ACCOUNTS_ENABLED", orca is not None), \
             patch.object(agentcat, "orca_account_cli", return_value="/fixture/orca"), \
             patch.object(agentcat, "_orca_account_list", side_effect=orca), \
             patch.object(agentcat, "probe_antigravity", return_value=None):
            agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, agentcat.run_cli_probes())
        return {row["label"]: row for row in agentcat.cli_probe_provider_instances()}

    def failing(self, provider, native, reason="cli_timeout"):
        return lambda home, *_, **__: {**self.probe_row(provider, home, native), "status": "error", "reason": reason, "windows": []}

    def aged(self, seconds):
        raw = agentcat.read_json(agentcat.CLI_PROBE_CACHE)
        for row in raw["results"]:
            row["fetchedAt"] -= seconds
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, raw)

    def test_one_failed_check_keeps_the_account_and_its_real_age(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider):
                home = agentcat.HOME / f".{provider}"
                if provider == "codex":
                    self._codex_auth(home, "one")
                else:
                    self._claude_journal(home, UUID_A)
                    self.account(home, "one")
                (row,) = self.run_probes(**{provider: lambda h, *_, **__: self.probe_row(provider, h, "one")}).values()
                self.assertFalse(row["limits"]["stale"])
                self.aged(3600)
                (kept,) = self.run_probes(**{provider: self.failing(provider, "one")}).values()
                self.assertEqual(kept["id"], row["id"])
                self.assertEqual(kept["limits"]["quotas"], row["limits"]["quotas"])
                self.assertTrue(kept["limits"]["stale"])
                # An ended login is an answer, not a failure: no numbers.
                ended = self.run_probes(**{provider: self.failing(provider, "one", "cli_login_expired")})
                self.assertEqual([r["limits"]["quotas"] for r in ended.values()], [] if provider == "codex" else [[]])
                agentcat.CLI_PROBE_CACHE.unlink()

    def test_a_home_the_scan_did_not_reach_keeps_its_account(self):
        work, private = agentcat.HOME / ".codex-2", agentcat.HOME / ".codex-3"
        for home, native in ((agentcat.HOME / ".codex", "main"), (work, "work"), (private, "private")):
            self._codex_auth(home, native)
            self._codex_session(home, {"main": UUID_A, "work": UUID_B, "private": UUID_C}[native])
        names = {agentcat.HOME / ".codex": "main", work: "work", private: "private"}
        probe = lambda home, *_, **__: self.probe_row("codex", home, names[home])
        everyone = {agentcat.provider_instance_id("codex", f"native:{n}") for n in names.values()}
        self.assertEqual({r["id"] for r in self.run_probes(codex=probe).values()}, everyone)
        # The daemon restarts on a busy machine: nothing remembered, no time to look.
        agentcat._HOME_CANDIDATES_KEY, agentcat._HOME_CANDIDATES_VALUE = None, {}
        with patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 0):
            self.assertEqual({r["id"] for r in self.run_probes(codex=probe).values()}, everyone)
            # The user's own choice still counts at once.
            agentcat.write_agentcat_settings({"homes": {"codex": {"excluded": [str(private)]}}})
            agentcat._HOME_CANDIDATES_KEY, agentcat._HOME_CANDIDATES_VALUE = None, {}
            self.assertNotIn(agentcat.provider_instance_id("codex", "native:private"),
                             {r["id"] for r in self.run_probes(codex=probe).values()})
        # A finished scan that no longer finds the home is evidence that it is gone.
        shutil.rmtree(work)
        agentcat._HOME_CANDIDATES_KEY = None
        self.assertEqual({r["id"] for r in self.run_probes(codex=probe).values()},
                         {agentcat.provider_instance_id("codex", "native:main")})

    def test_an_account_signed_in_only_in_orca_is_not_shown_as_signed_out(self):
        default = agentcat.HOME / ".claude"
        self._claude_journal(default, UUID_A)
        identity = {"oauthAccount": {"accountUuid": "main", "emailAddress": "main@example.test"}}
        (default / ".claude.json").write_text(json.dumps(identity))
        profile = agentcat.HOME / "Library/Application Support/orca/claude-profiles/p-1/home"
        profile.mkdir(parents=True)
        (profile / ".claude.json").write_text(json.dumps(identity))
        now = int(time.time())
        payload = {"ok": True, "result": {
            "claude": {"accounts": [{"id": "p-1", "email": "main@example.test", "managedAuthRuntime": "host", "home": str(profile)}]},
            "rateLimits": {"claude": {
                "weekly": {"usedPercent": 57, "windowMinutes": 10080, "resetsAt": (now + 86400) * 1000},
                "status": "ok", "updatedAt": now * 1000, "usageMetadata": {"authProvenance": "profile:p-1"}}}}}
        signed_out = lambda home, *_, **__: {**self.failing("claude", "main", "cli_login_expired")(home), "email": "main@example.test"}
        (row,) = self.run_probes(claude=signed_out, orca=lambda *_: payload).values()
        self.assertEqual((row["limits"]["weeklyUsedPercent"], row["limits"]["stale"], row["account"]["email"]),
                         (57.0, False, "main@example.test"))
        # A busy Orca does not sign the account out; its numbers just get old.
        self.aged(1200)
        def busy(*_):
            raise agentcat.subprocess.TimeoutExpired("orca", 90)
        (kept,) = self.run_probes(claude=signed_out, orca=busy).values()
        self.assertEqual((kept["id"], kept["limits"]["weeklyUsedPercent"], kept["limits"]["stale"]), (row["id"], 57.0, True))
        # The account's own CLI home answers again: that answer wins.
        live = lambda home, *_, **__: {**self.probe_row("claude", home, "main"), "email": "main@example.test"}
        (own,) = self.run_probes(claude=live, orca=lambda *_: payload).values()
        self.assertEqual(own["limits"]["quotas"][0]["usedPercent"], 5)
        # Signed out everywhere: say so.
        payload["result"]["claude"]["accounts"] = []
        (gone,) = self.run_probes(claude=signed_out, orca=lambda *_: payload).values()
        self.assertEqual((gone["limits"]["quotas"], gone["limits"]["reason"]), ([], "cli_login_expired"))

    def test_a_folder_nobody_signed_in_to_is_not_an_account(self):
        nobody = {"status": "error", "reason": "cli_login_expired", "email": None, "accountID": None}
        default, found, adopted = (agentcat.HOME / name for name in (".claude", ".claude-2", ".claude-3"))
        for home, session in ((default, UUID_A), (found, UUID_B), (adopted, UUID_C)):
            self._claude_journal(home, session)
            (home / ".claude.json").write_text('{"userID": "u"}')
        self._adopt("claude", adopted)
        probed = []
        def signed_out(home, *_, **__):
            probed.append(home.name)
            return {**self.probe_row("claude", home, "none"), **nobody, "windows": []}
        rows = self.run_probes(claude=signed_out)
        self.assertEqual(sorted(probed), [".claude", ".claude-2", ".claude-3"])
        # The default home and the one the user added still say that a login is missing.
        shown = {row["homeKey"] for row in agentcat.read_json(agentcat.CLI_PROBE_CACHE)["results"]}
        self.assertEqual(shown, {agentcat.cli_probe.home_key(home) for home in (default, adopted)})
        self.assertEqual({row["limits"]["reason"] for row in rows.values()}, {"cli_login_expired"})
        # Once somebody signs in there, it is an account like any other.
        self.run_probes(claude=lambda home, *_, **__: self.probe_row("claude", home, home.name))
        self.assertEqual(len(agentcat.read_json(agentcat.CLI_PROBE_CACHE)["results"]), 3)

    def test_copilot_accounts_stay_when_gh_does_not_answer(self):
        rows = [{**self.probe_row("copilot", Path("gh") / name, name)} for name in ("one", "two")]
        self.assertEqual(len(self.run_probes(copilot=lambda: rows)), 2)
        def busy():
            raise agentcat.subprocess.TimeoutExpired("gh", 10)
        self.assertEqual(len(self.run_probes(copilot=busy)), 2)
        self.assertEqual(self.run_probes(copilot=lambda: []), {})

    def test_explicit_remote_homes_still_read_while_auto_homes_are_skipped(self):
        signatures = agentcat.home_signatures
        default = agentcat.HOME / ".codex"
        adopted = agentcat.HOME / "adopted"
        auto = agentcat.HOME / "automatic"
        for i, home in enumerate((default, adopted, auto)):
            self._codex_session(home, f"00000000-0000-4000-8000-{i:012d}")
        self._adopt("codex", adopted)
        class RemoteFS(signatures.LocalFS):
            def __init__(self, deadline):
                self.deadline = deadline
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def is_local(self, path):
                return not any(path == h or h in path.parents for h in (default, adopted, auto))
        with patch.object(signatures, "BoundedFS", RemoteFS):
            self.assertEqual(set(agentcat.tracked_provider_homes("codex")), {default, adopted})
            self.assertEqual(agentcat.codex_sessions_snapshot(force_rebuild=True)["tokens"]["all"], 400)

    def test_mirror_unique_usage_reaches_its_account_and_keeps_files_without_uuid(self):
        primary = agentcat.HOME / ".codex"
        for i in range(9):
            self._codex_session(primary, f"00000000-0000-4000-8000-{i:012d}")
        self._codex_auth(primary, "same-account")
        mirror = agentcat.HOME / "mirror"
        shutil.copytree(primary, mirror)
        self._codex_session(mirror, UUID_B, tokens=999)
        anonymous = self._codex_session(mirror, UUID_C, tokens=50)
        anonymous = anonymous.rename(anonymous.parent / "new-session.jsonl")
        self.assertIn(anonymous, agentcat.codex_session_files())
        result = agentcat.codex_sessions_snapshot(force_rebuild=True)
        self.assertEqual(result["tokens"]["all"], 3898)
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("codex", primary, "same-account")]})
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["usage"]["today"], 3898)

    def test_failed_probe_tries_next_home_of_same_account(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                default = agentcat.HOME / f".{provider}"
                adopted = agentcat.HOME / f"{provider}-work"
                third = agentcat.HOME / f"{provider}-other"
                for home in (default, adopted, third):
                    if provider == "codex":
                        self._codex_auth(home, "same-account")
                    else:
                        self._claude_journal(home, UUID_A)
                        self.account(home, "same-account")
                self._adopt(provider, adopted)
                success = self.probe_row(provider, adopted, "same-account")
                expired = dict(self.probe_row(provider, default, "same-account"),
                               status="error", reason="cli_login_expired", windows=[])
                other = "claude" if provider == "codex" else "codex"
                with patch.object(agentcat.cli_probe, f"probe_{provider}_home", side_effect=[expired, success]) as probe, \
                     patch.object(agentcat.cli_probe, f"probe_{other}_home", return_value={"status": "error", "homeKey": "unknown"}), \
                     patch.object(agentcat.shutil, "which", return_value=None), \
                     patch.object(agentcat, "probe_antigravity", return_value=None):
                    rows = agentcat.run_cli_probes()["results"]
                self.assertEqual([c.args[0] for c in probe.call_args_list], [default, adopted])
                self.assertIn(success, rows)

    def test_five_claude_homes_distinct_accounts_auto_tracked_with_usage(self):
        homes = [agentcat.HOME / (".claude" if i == 1 else f".claude{i}") for i in range(1, 6)]
        rows = []
        for i, home in enumerate(homes, 1):
            self._claude_journal(home, f"00000000-0000-4000-8000-{i:012d}")
            self.account(home, f"account-{i}")
            rows.append(self.probe_row("claude", home, f"account-{i}"))
        self.assertEqual(set(agentcat.tracked_provider_homes("claude")), set(homes))
        snapshot = agentcat.claude_snapshot()
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": rows})
        instances = agentcat.cli_probe_provider_instances()
        self.assertEqual(len(instances), 5)
        block = agentcat.home_discovery_snapshot()["claude"]["discovered"]
        for period in ("today", "week", "month"):
            self.assertEqual(sum(item["usage"][period] for item in block), snapshot["tokens"][period])
            self.assertEqual(sum(item["usage"][period] for item in instances), snapshot["tokens"][period])
        self.assertEqual(sum(item["usage"]["all"] for item in block), 150)
        self.assertNotIn("account-", json.dumps(block))

    def test_large_claude_siblings_without_launchers_merge_only_the_same_login(self):
        homes = [agentcat.HOME / name for name in (".claude", ".claude2", ".claude3", ".claude-work", ".claude5")]
        accounts = ("personal", "shared", "second", "work", "shared")
        for i, (home, account) in enumerate(zip(homes, accounts)):
            journal = self._claude_journal(home, f"00000000-0000-4000-8000-{i:012d}")
            journal.write_text('{}\n' * 24 + journal.read_text())
            config = agentcat.HOME / ".claude.json" if i == 0 else home / ".claude.json"
            config.write_text(json.dumps({"projects": {"padding": "x" * 70000},
                                          "oauthAccount": {"accountUuid": account,
                                                           "emailAddress": f"{account}@example.test"}}))
        for name, home in (("claude2", homes[1]), ("claude5", homes[4])):
            self.launcher(name, "claude", home)

        def probe(home, default, executable, **kwargs):
            identity = agentcat.cli_probe.claude_identity(home, default)
            return dict(self.probe_row("claude", home, identity["accountID"]), **identity)

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(homes[1])}), \
             patch.object(agentcat.cli_probe, "probe_claude_home", side_effect=probe) as claude_probe, \
             patch.object(agentcat.cli_probe, "probe_codex_home", return_value={"status": "error", "homeKey": "unknown"}), \
             patch.object(agentcat.shutil, "which", return_value=None), \
             patch.object(agentcat, "probe_antigravity", return_value=None):
            candidates = agentcat.provider_home_candidates("claude")
            self.assertEqual({c["path"] for c in candidates if c["state"] == "tracked"}, set(homes))
            self.assertTrue(all("classification.ambiguous" not in c["evidence"] for c in candidates))
            self.assertTrue(all(not c["launchers"] for c in candidates if c["path"] in (homes[2], homes[3])))
            result = agentcat.run_cli_probes()
            self.assertEqual({c.args[0] for c in claude_probe.call_args_list}, set(homes))
            agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, result)
            snapshot = agentcat.claude_snapshot()
            instances = agentcat.cli_probe_provider_instances()
        self.assertEqual(len(instances), 4)
        self.assertEqual({c["account"]["email"] for c in instances},
                         {f"{account}@example.test" for account in accounts})
        shared = next(c for c in instances if c["account"]["email"] == "shared@example.test")
        self.assertEqual(shared["launchers"], ["claude2", "claude5"])
        self.assertEqual(shared["profileCount"], 2)
        self.assertEqual(shared["usage"]["today"], 60)
        self.assertEqual(sum(c["usage"]["today"] for c in instances), snapshot["tokens"]["today"])

        agentcat.write_agentcat_settings({"homes": {"claude": {"excluded": [str(homes[2])]}}})
        self.assertNotIn(homes[2], agentcat.tracked_provider_homes("claude"))
        self.assertEqual(len(agentcat.cli_probe_provider_instances()), 3)

    def test_automatic_foreign_and_unidentified_homes_are_not_counted(self):
        buddy = agentcat.HOME / ".codebuddy"
        self._claude_journal(buddy, UUID_A)
        (buddy / ".codebuddy.json").write_text("{}")
        homes = []
        for name, brand in ((".grok", "grok"), (".trappist-grok-lean", "grok"), (".kimi-code", "kimi")):
            home = agentcat.HOME / name
            self._codex_session(home, UUID_B)
            (home / "config.toml").write_text(f'model_provider = "{brand}"\n')
            homes.append(home)
        ambiguous = agentcat.HOME / "lookalike"
        (ambiguous / "sessions").mkdir(parents=True)
        (ambiguous / "sessions/session.jsonl").write_text('{}\n')
        candidates = {c["path"]: c for c in agentcat.provider_home_candidates("codex")}
        self.assertNotIn(ambiguous, candidates)
        for home in homes:
            self.assertEqual(candidates[home]["state"], "foreign")
            self.assertNotIn(home, agentcat.tracked_provider_homes("codex"))
        self.assertNotIn(buddy, agentcat.tracked_provider_homes("claude"))
        self.assertEqual(agentcat.codex_session_files(), [])

    def test_explicit_homes_remain_tracked_despite_conflicts_or_budget(self):
        default = agentcat.HOME / ".codex"
        self._codex_session(default, UUID_A)
        (default / "config.toml").write_text('model_provider = "grok"\n')
        adopted = agentcat.HOME / ".codebuddy"
        self._claude_journal(adopted, UUID_B)
        (adopted / ".codebuddy.json").write_text("{}")
        self._adopt("claude", adopted)
        for limits in (agentcat.home_signatures.ScanLimits(), agentcat.home_signatures.ScanLimits(seconds=0)):
            with self.subTest(seconds=limits.seconds), patch.object(agentcat.home_signatures, "ScanLimits", return_value=limits):
                self._reset_discovery_cache()
                self.assertIn(default, agentcat.tracked_provider_homes("codex"))
                self.assertIn(adopted, agentcat.tracked_provider_homes("claude"))

    def test_real_size_homes_are_tracked_within_each_home_budget(self):
        codex = agentcat.HOME / ".codex"
        self._codex_auth(codex, "large-codex")
        for day in range(1, 31):
            directory = codex / "sessions/2026/09" / f"{day:02d}"
            directory.mkdir(parents=True)
            for item in range(500):
                sid = f"00000000-0000-4000-8000-{day * 500 + item:012d}"
                (directory / f"rollout-2026-09-{day:02d}-{sid}.jsonl").write_text('{"payload":{"originator":"codex_cli_rs"}}\n')
        claude = agentcat.HOME / ".claude2"
        for project in range(30):
            for item in range(20):
                self._claude_journal(claude, f"10000000-0000-4000-8000-{project * 20 + item:012d}", project=f"project-{project:02d}")
        self.account(claude, "large-claude")
        signatures = agentcat.home_signatures
        for home, provider in ((codex, "codex"), (claude, "claude")):
            with self.subTest(provider=provider):
                start = time.monotonic()
                result = signatures.classify_home(home)
                self.assertLess(time.monotonic() - start, signatures.ScanLimits().seconds)
                self.assertEqual((result["provider"], result["kind"]), (provider, "provider"))
        start = time.monotonic()
        block = agentcat.home_discovery_snapshot(force=True)
        self.assertLess(time.monotonic() - start, agentcat.HOME_DISCOVERY_TIME_BUDGET_SECONDS)
        self.assertIn("~/.codex", block["codex"]["tracked"])
        self.assertIn("~/.claude2", block["claude"]["tracked"])

    def test_owner_regression_table_and_candidate_order_independence(self):
        expected = {"claude": {}, "codex": {}}
        # The owner's HOME has ~160 entries; unrelated ones sorted before the
        # real homes must not use up the auto-candidate cap.
        for i in range(agentcat.HOME_DISCOVERY_MAX_CANDIDATES * 3):
            (agentcat.HOME / f".aaa-unrelated-{i:03d}" / "cache").mkdir(parents=True)
        for i in range(1, 6):
            home = agentcat.HOME / (".claude" if i == 1 else f".claude{i}")
            self._claude_journal(home, f"10000000-0000-4000-8000-{i:012d}")
            self.account(home, f"claude-{i}")
            if i > 1:
                self.launcher(f"claude{i}", "claude", home)
            # A generic foreign layout marker must not add a Codex row.
            (home / "sessions").mkdir()
            expected["claude"][home] = "tracked"
        buddy = agentcat.HOME / ".codebuddy"
        self._claude_journal(buddy, UUID_C)
        (buddy / ".codebuddy.json").write_text("{}")
        expected["claude"][buddy] = "foreign"
        primary = agentcat.HOME / ".codex"
        second = agentcat.HOME / ".codex-2"
        self._codex_session(primary, UUID_A)
        self._codex_session(second, UUID_B)
        orca = agentcat.HOME / "Library/Application Support/orca"
        own = orca / "codex-accounts/34c5/home"
        self._codex_session(own, UUID_C)
        # An index identifies archived/moved sessions independently of paths.
        (own / "session_index.jsonl").write_text(json.dumps({"id": UUID_C}) + "\n")
        mirror = orca / "codex-accounts/305c/home"
        shutil.copytree(primary, mirror)
        runtime = orca / "codex-runtime-home/home"
        shutil.copytree(own, runtime)
        for home in (primary, second, own):
            expected["codex"][home] = "tracked"
        for home in (mirror, runtime):
            expected["codex"][home] = "mirror"
        for name, brand in ((".grok", "openai"), (".trappist-grok-lean", "grok"), (".kimi-code", "kimi"), (".progrok", "grok")):
            home = agentcat.HOME / name
            rollout = self._codex_session(home, UUID_A)
            with rollout.open("a") as handle:
                handle.write(json.dumps({"payload": {"originator": "kimi_cli" if brand == "kimi" else "grok_cli"}}) + "\n")
            (home / "config.toml").write_text(f'model_provider = "{brand}"\n')
            expected["codex"][home] = "foreign"
        for name in (".cursor", ".gstack", ".factory", ".maestro", ".paperclip", ".paperclip-ko", "jeomjip-agent"):
            home = agentcat.HOME / name
            (home / "projects").mkdir(parents=True)
            (home / "settings.json").write_text("{}")
            (home / "config.toml").write_text('theme = "dark"\n')
            (home / "sessions").mkdir()
            (home / "sessions/unrelated.jsonl").write_text("{}\n")
        collect = agentcat.home_signatures.collect_candidates
        for reverse in (False, True):
            # Correctness, not speed: a slow runner must not turn this into a budget test.
            with self.subTest(reverse=reverse), patch.object(agentcat, "HOME_DISCOVERY_TIME_BUDGET_SECONDS", 120.0), \
                    patch.object(agentcat.home_signatures, "collect_candidates",
                    side_effect=lambda *a, **kw: list(reversed(collect(*a, **kw))) if reverse else collect(*a, **kw)):
                self._reset_discovery_cache()
                for provider in expected:
                    actual = {c["path"]: c["state"] for c in agentcat.provider_home_candidates(provider)}
                    self.assertEqual(actual, expected[provider])

    def test_indexed_mirrors_cover_moved_and_unsampled_sessions_read_only(self):
        primary = agentcat.HOME / ".codex"
        primary.mkdir()
        self._codex_auth(primary, "indexed")
        ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1000)]
        # The state index covers sessions outside the owner's filename sample.
        database = primary / "state_5.sqlite"
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
            conn.executemany("INSERT INTO threads VALUES (?)", [(sid,) for sid in ids])
        mirror = agentcat.HOME / "Library/Application Support/orca/codex-runtime-home/home"
        for i, sid in enumerate(ids):
            self._codex_session(primary, sid)
            copied = self._codex_session(mirror, sid, day="07", tokens=200)
            with copied.open("a") as handle:
                handle.write("{}\n")
        index = mirror / "session_index.jsonl"
        index.write_text("".join(json.dumps({"id": sid}) + "\n" for sid in ids))
        unique = self._codex_session(mirror, UUID_C, day="07", tokens=999)
        before_db, before_index = database.read_bytes(), index.read_bytes()
        candidates = {c["path"]: c for c in agentcat.provider_home_candidates("codex")}
        self.assertEqual(candidates[mirror]["state"], "mirror")
        self.assertEqual(len(candidates[primary]["_sessionIds"]), 1000)
        files = agentcat.codex_session_files()
        self.assertEqual(len(files), 1001)
        self.assertIn(unique, files)
        self.assertTrue(all(mirror in p.parents for p in files))
        self.assertEqual(database.read_bytes(), before_db)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertFalse((primary / "state_5.sqlite-journal").exists())

    def test_unindexed_mirror_checks_unsampled_ids_against_owner_paths(self):
        primary = agentcat.HOME / ".codex"
        for i in range(300):
            self._codex_session(primary, f"00000000-0000-4000-8000-{i:012d}")
        mirror = agentcat.HOME / "mirror"
        shutil.copytree(primary, mirror)
        unique = self._codex_session(mirror, UUID_C, tokens=999)
        candidates = {c["path"]: c for c in agentcat.provider_home_candidates("codex")}
        self.assertEqual(candidates[mirror]["state"], "mirror")
        self.assertGreaterEqual(len(candidates[mirror]["_mirrorOwners"]), 255)
        files = agentcat.codex_session_files()
        self.assertEqual(len(files), 301)
        self.assertIn(unique, files)

    def test_orca_mirror_has_zero_usage_and_no_probe(self):
        primary = agentcat.HOME / ".codex"
        first = self._codex_session(primary, UUID_A)
        mirror = agentcat.HOME / "Library/Application Support/orca/codex-accounts/mirror/home"
        shutil.copytree(primary, mirror)
        candidate = next(c for c in agentcat.provider_home_candidates("codex") if c["path"] == mirror)
        self.assertEqual(candidate["state"], "mirror")
        self.assertNotIn(mirror, agentcat.tracked_provider_homes("codex"))
        result = agentcat.codex_sessions_snapshot(force_rebuild=True)
        block = agentcat.home_discovery_snapshot()["codex"]["discovered"]
        self.assertEqual(sum(c["usage"]["all"] for c in block), result["tokens"]["all"])
        self.assertEqual(next(c["usage"]["all"] for c in block if c["state"] == "mirror"), 0)
        with patch.object(agentcat.cli_probe, "probe_codex_home", return_value=self.probe_row("codex", primary, "account")) as probe, \
             patch.object(agentcat.shutil, "which", return_value=None), \
             patch.object(agentcat, "probe_antigravity", return_value=None), \
             patch.object(agentcat.cli_probe, "probe_claude_home", return_value={}):
            agentcat.run_cli_probes()
        self.assertEqual([c.args[0] for c in probe.call_args_list], [primary])
        self.assertEqual(agentcat.codex_session_files(), [first])

    def test_ninety_percent_mirror_keeps_unique_tail_and_longer_copy_wins(self):
        primary = agentcat.HOME / ".codex"
        for i in range(9):
            self._codex_session(primary, f"00000000-0000-4000-8000-{i:012d}")
        mirror = agentcat.HOME / "mirror"
        shutil.copytree(primary, mirror)
        extra = self._codex_session(mirror, UUID_C, tokens=999)
        first = next((mirror / "sessions").rglob("*.jsonl"))
        if first != extra:
            with first.open("a") as handle:
                handle.write('{}\n')
        candidates = agentcat.provider_home_candidates("codex")
        self.assertEqual(next(c["state"] for c in candidates if c["path"] == mirror), "mirror")
        files = agentcat.codex_session_files()
        self.assertEqual(len(files), 10)
        self.assertIn(extra, files)
        self.assertIn(first, files)
        self.assertEqual(agentcat.codex_sessions_snapshot(force_rebuild=True)["tokens"]["all"], 3798)
        block = agentcat.home_discovery_snapshot()["codex"]["discovered"]
        self.assertEqual(next(c["usage"]["all"] for c in block if c["state"] == "mirror"), 1998)
        self.assertEqual(sum(c["usage"]["all"] for c in block), 3798)

    def test_launcher_outside_home_named_label_and_private_path(self):
        home = self.root / "outside/team"
        self._codex_session(home, UUID_A)
        self._codex_auth(home, "team-account")
        self.launcher("codex-team", "codex", home)
        candidate = next(c for c in agentcat.provider_home_candidates("codex") if c["path"] == home)
        self.assertEqual(candidate["source"], "launcher")
        self.assertEqual(candidate["launchers"], ["codex-team"])
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("codex", home, "team-account")]})
        agentcat.codex_sessions_snapshot(force_rebuild=True)
        row = agentcat.cli_probe_provider_instances()[0]
        self.assertEqual(row["label"], "Codex · codex-team")
        self.assertEqual(row["usage"]["today"], 200)
        block = agentcat.home_discovery_snapshot()
        self.assertNotIn(str(self.root), json.dumps(block))
        self.assertRegex(next(c["path"] for c in block["codex"]["discovered"] if c["id"] == candidate["id"]), r"^~/<external-[0-9a-f]{12}>$")

    def test_alias_free_label_keeps_default_and_claude_launcher_labels(self):
        home = agentcat.HOME / ".claude3"
        self._claude_journal(home, UUID_A)
        self.account(home, "claude-account")
        row = self.probe_row("claude", home, "claude-account")
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [row]})
        original = agentcat.cli_probe_provider_instances()[0]["label"]
        self.assertNotEqual(original, "Claude · claude3")
        self.launcher("claude3", "claude", home)
        self._reset_discovery_cache()
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["label"], "Claude · claude3")

    def test_same_account_homes_sum_after_dedup_and_exclusion_beats_auto(self):
        homes = [agentcat.HOME / ".codex", agentcat.HOME / "unusual"]
        for home, sid in zip(homes, (UUID_A, UUID_B)):
            self._codex_session(home, sid)
            self._codex_auth(home, "same-account")
        snapshot = agentcat.codex_sessions_snapshot(force_rebuild=True)
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("codex", home, "same-account") for home in homes]})
        rows = agentcat.cli_probe_provider_instances()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["usage"]["today"], snapshot["tokens"]["today"])
        self.assertEqual(rows[0]["profileCount"], 2)
        agentcat.write_agentcat_settings({"homes": {"codex": {"excluded": [str(homes[1])]}}})
        self.assertNotIn(homes[1], agentcat.tracked_provider_homes("codex"))
        after = agentcat.codex_sessions_snapshot()
        self.assertEqual(after["tokens"]["all"], 200)
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["usage"]["today"], 200)

    def test_observed_account_switch_does_not_assign_history_to_new_account(self):
        home = agentcat.HOME / "claude-team"
        self._claude_journal(home, UUID_A)
        self.account(home, "before")
        agentcat.claude_snapshot()
        self.account(home, "after")
        self._reset_discovery_cache()
        self._claude_journal(home, UUID_B)
        agentcat.claude_snapshot()
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("claude", home, "after")]})
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["usage"]["today"], 30)
        block = agentcat.home_discovery_snapshot()["claude"]["discovered"]
        self.assertEqual(sum(c["usage"]["all"] for c in block), 60)

    def test_default_exclusion_is_respected(self):
        home = agentcat.HOME / ".codex"
        self._codex_session(home, UUID_A)
        agentcat.write_agentcat_settings({"homes": {"codex": {"excluded": [str(home)]}}})
        self.assertEqual(agentcat.tracked_provider_homes("codex"), [])
        self.assertEqual(agentcat.codex_session_files(), [])

    def test_cached_quota_cannot_reintroduce_excluded_home(self):
        home = agentcat.HOME / "team"
        self._codex_session(home, UUID_A)
        self._codex_auth(home, "account")
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("codex", home, "account")]})
        self.assertEqual(len(agentcat.cli_probe_provider_instances()), 1)
        agentcat.write_agentcat_settings({"homes": {"codex": {"excluded": [str(home)]}}})
        self.assertEqual(agentcat.cli_probe_provider_instances(), [])

    def test_runtime_mirror_is_compared_after_all_direct_homes(self):
        primary = agentcat.HOME / ".codex"
        second = agentcat.HOME / ".codex-2"
        self._codex_session(primary, UUID_A)
        second_file = self._codex_session(second, UUID_B)
        mirror = agentcat.HOME / "Library/Application Support/orca/codex-accounts/full/home"
        shutil.copytree(primary, mirror)
        target = mirror / second_file.relative_to(second)
        shutil.copy2(second_file, target)
        candidates = {c["path"]: c for c in agentcat.provider_home_candidates("codex")}
        self.assertEqual(candidates[second]["state"], "tracked")
        self.assertEqual(candidates[mirror]["state"], "mirror")
        self.assertEqual(agentcat.codex_sessions_snapshot(force_rebuild=True)["tokens"]["all"], 400)

    def test_longer_copy_appearing_after_cursor_does_not_add_history_twice(self):
        primary = agentcat.HOME / ".codex"
        original = self._codex_session(primary, UUID_A)
        first = agentcat.codex_sessions_snapshot()
        mirror = agentcat.HOME / "mirror"
        shutil.copytree(primary, mirror)
        copied = mirror / original.relative_to(primary)
        with copied.open("a") as handle:
            handle.write('{}\n')
        self._reset_discovery_cache()
        second = agentcat.codex_sessions_snapshot()
        self.assertEqual(second["tokens"], first["tokens"])
        self.assertEqual(agentcat.codex_session_files(), [copied])
        self.assertEqual(sum(c["usage"]["all"] for c in agentcat.home_discovery_snapshot()["codex"]["discovered"]), 200)

    def test_account_switch_baseline_survives_a_dedup_rebuild(self):
        home = agentcat.HOME / ".codex"
        self._codex_session(home, UUID_A)
        self._codex_auth(home, "before")
        agentcat.codex_sessions_snapshot()
        self._codex_auth(home, "after")
        self._reset_discovery_cache()
        agentcat.codex_sessions_snapshot()
        agentcat.write_json_atomic(agentcat.CLI_PROBE_CACHE, {"results": [self.probe_row("codex", home, "after")]})
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["usage"]["today"], 0)
        self._codex_session(home, UUID_B)
        agentcat.codex_sessions_snapshot()
        mirror = agentcat.HOME / "mirror"
        shutil.copytree(home, mirror)
        copied = next((mirror / "sessions").rglob("*.jsonl"))
        with copied.open("a") as handle:
            handle.write('{}\n')
        self._reset_discovery_cache()
        agentcat.codex_sessions_snapshot()
        self.assertEqual(agentcat.cli_probe_provider_instances()[0]["usage"]["today"], 200)

    def test_sandbox_discards_ambient_home_override(self):
        from sandbox import redirect_module_paths, restore_module_paths
        outside = self.root / "ambient"
        self._codex_session(outside, UUID_A)
        with patch.dict(os.environ, {"CODEX_HOME": str(outside)}):
            originals = redirect_module_paths(agentcat, agentcat.HOME, agentcat.AGENTCAT_HOME)
            try:
                self.assertNotIn("CODEX_HOME", os.environ)
                self.assertNotIn(outside, agentcat.tracked_provider_homes("codex"))
            finally:
                restore_module_paths(agentcat, originals)
            self.assertEqual(os.environ["CODEX_HOME"], str(outside))

    def test_daemon_env_alternate_claude_home_is_probed_as_an_alternate(self):
        home = agentcat.HOME / ".claude3"
        self._claude_journal(home, UUID_A)
        self.account(home, "alternate")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}), \
             patch.object(agentcat.cli_probe, "probe_claude_home", return_value={}) as probe, \
             patch.object(agentcat.cli_probe, "probe_codex_home", return_value={"homeKey": "unknown", "status": "error"}), \
             patch.object(agentcat.shutil, "which", return_value=None), \
             patch.object(agentcat, "probe_antigravity", return_value=None):
            agentcat.run_cli_probes()
        self.assertEqual(probe.call_args.args[0], home)
        self.assertEqual(probe.call_args.args[1], agentcat.HOME / ".claude")


if __name__ == "__main__":
    unittest.main()
