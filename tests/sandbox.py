"""Redirect every real filesystem path a loaded agentcat module holds.

Each test module loads its own copy of `bin/agentcat` via SourceFileLoader, and
that copy computes its paths from the *real* `$HOME` at import time. A test that
swaps only `HOME`/`AGENTCAT_HOME` leaves the rest — telemetry logs, usage
caches, cursors — pointing at the developer's live install, so anything that
walks the full snapshot touches real state.

That is not hypothetical: it truncated a real 8.9 GB telemetry log during
development of the rotation fix. `redirect_module_paths` swaps all of them and
`assert_sandboxed` fails loudly if a new module-level path is ever added without
being redirected here.
"""

from pathlib import Path
import os
import subprocess
import sys
from unittest.mock import patch


_ANTIGRAVITY_KEYCHAIN_ATTEMPTS = 0


def _guard_antigravity_keychain(event, args):
    global _ANTIGRAVITY_KEYCHAIN_ATTEMPTS
    if sys.platform != 'darwin' or event != 'subprocess.Popen' or len(args) < 2:
        return
    executable, command = args[:2]
    if isinstance(command, str):
        # Recognize simple argument strings only, never parse arbitrary shell or
        # Windows quoting. Unrecognized strings must not disrupt other tests.
        words = []
        for word in command.split():
            if len(word) >= 2 and word[0] in ('"', "'") and word[-1] == word[0]:
                word = word[1:-1]
            if '"' in word or "'" in word:
                return
            words.append(word)
        command = words
    if (not isinstance(command, (list, tuple)) or len(command) < 2
            or not all(isinstance(word, str) for word in command)):
        return
    try:
        name = Path(os.fsdecode(executable or command[0])).name
    except (TypeError, ValueError):
        return
    options = set(zip(command[2:], command[3:]))
    if (name == 'security' and command[1] == 'find-generic-password' and '-w' in command
            and ('-s', 'gemini') in options and ('-a', 'antigravity') in options):
        _ANTIGRAVITY_KEYCHAIN_ATTEMPTS += 1
        raise AssertionError('real Antigravity Keychain access attempted; inject the runner')


sys.addaudithook(_guard_antigravity_keychain)


def _missing_antigravity_keychain(command, **kwargs):
    return subprocess.CompletedProcess(command, 44, b'')


def _redirect(home: Path, agentcat_home: Path) -> dict:
    """Sandbox value for each module-level path constant."""
    return {
        "HOME": home,
        "HOME_DISCOVERY_LAUNCHER_DIRS": (str(home / "system-bin"),),
        "AGENTCAT_HOME": agentcat_home,
        "EVENTS_DB": agentcat_home / "events.sqlite",
        "LATEST_SNAPSHOT": agentcat_home / "latest-snapshot.json",
        "LIMITS_FILE": agentcat_home / "limits.json",
        "AGENTCAT_KEYS_FILE": agentcat_home / "keys.json",
        "OPENROUTER_CONNECTIONS_FILE": agentcat_home / "openrouter-connections.json",
        "CODEX_CONNECTIONS_FILE": agentcat_home / "codex-connections.json",
        "CLI_PROBE_CACHE": agentcat_home / "cli-probe.json",
        "CODEX_CONNECTIONS_PROFILES_DIR": agentcat_home / "codex-connection-profiles",
        "LOOPBACK_CONTROL_TOKEN_FILE": agentcat_home / "loopback-control-token",
        "LIVE_LIMITS_CACHE": agentcat_home / "live-limits-cache.json",
        "PROVIDER_INSTANCE_SECRET": agentcat_home / "provider-instance.key",
        "JOURNAL_CURSOR_FILE": agentcat_home / "jsonl-cursor.json",
        "CODEX_SESSIONS_CURSOR_FILE": agentcat_home / "codex-sessions-cursor.json",
        "CLAUDE_SOURCE_MEMO_FILE": agentcat_home / "claude-source-memo.json",
        "ANTIGRAVITY_MEMO_FILE": agentcat_home / "antigravity-memo.json",
        "CODEX_USAGE_BREAKDOWN_CACHE": agentcat_home / "codex-usage-breakdown-cache.json",
        "CLAUDE_CONFIG_DIR": home / ".claude",
        "CLAUDE_PROJECTS_DIR": home / ".claude" / "projects",
        "GEMINI_TELEMETRY": agentcat_home / "gemini" / "telemetry.log",
        "GEMINI_USAGE_CACHE": agentcat_home / "gemini-usage-cache.json",
        "ANTIGRAVITY_CLI_DIR": home / ".gemini" / "antigravity-cli",
        "ANTIGRAVITY_TELEMETRY": agentcat_home / "gemini" / "antigravity-telemetry.log",
        "ANTIGRAVITY_USAGE_CACHE": agentcat_home / "antigravity-usage-cache.json",
        "ANTIGRAVITY_OAUTH_TOKEN": home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
        "ANTIGRAVITY_APP_DIR": home / ".gemini" / "antigravity",
        "ANTIGRAVITY_APP_OAUTH_TOKEN": home / ".gemini" / "jetski-standalone-oauth-token",
        "ANTIGRAVITY_CLIENT_CACHE": agentcat_home / "antigravity-oauth-client.json",
        "PRICING_CACHE_FILE": agentcat_home / "pricing-cache.json",
        "REFLECT_DB": agentcat_home / "reflect.db",
        "REFLECT_CONFIG_FILE": agentcat_home / "reflect.json",
        "REFLECT_SCRATCH_DIR": agentcat_home / "reflect-scratch",
        "REFLECT_OPENCODE_STORAGE": home / ".local" / "share" / "opencode" / "storage",
        "REFLECT_COPILOT_SESSION_STATE": home / ".copilot" / "session-state",
        "REFLECT_GROK_HOME": home / ".grok",
        "REFLECT_GEMINI_TMP": home / ".gemini" / "tmp",
        "REFLECT_CURSOR_CHATS": home / ".cursor" / "chats",
        "REFLECT_CURSOR_WORKSPACE_STORAGE": home / "Library" / "Application Support" / "Cursor" / "User" / "workspaceStorage",
        "REFLECT_KIMI_HOME": home / ".kimi-code",
        "LAUNCHD_AGENT_PLIST": home / "Library" / "LaunchAgents" / "agentcatd.plist",
        "WINDOWS_LEGACY_STARTUP_SCRIPT": home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "AgentCatD.vbs",
    }


def redirect_module_paths(module, home: Path, agentcat_home: Path) -> dict:
    """Point every path constant at the sandbox. Returns the originals."""
    originals = {}
    for name, value in (("antigravity_keychain_run", _missing_antigravity_keychain),
                        ("_ANTIGRAVITY_KEYCHAIN_CACHE", None), ("_ANTIGRAVITY_KEYCHAIN_WARNED", False)):
        if hasattr(module, name):
            originals[name] = getattr(module, name)
            setattr(module, name, value)
    # A fake HOME does not neutralize a launcher-inherited CODEX_HOME. Remove
    # ambient CLI overrides before any discovery/probe runs; tests can inject
    # their own overrides after redirecting, and restoration is paired below.
    env_patch = patch.dict(os.environ, {}, clear=False)
    env_patch.start()
    originals["_sandbox_env_patch"] = env_patch
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "GROK_HOME", "KIMI_HOME", "GEMINI_CLI_HOME"):
        os.environ.pop(key, None)
    # Snapshot tests must never call the developer's running Orca account API.
    if hasattr(module, "ORCA_ACCOUNTS_ENABLED"):
        originals["ORCA_ACCOUNTS_ENABLED"] = module.ORCA_ACCOUNTS_ENABLED
        module.ORCA_ACCOUNTS_ENABLED = False
    # Async work must not outlive fixture paths/network patches. Dedicated
    # worker tests opt in with a controlled scheduler and drain it explicitly.
    if hasattr(module, "schedule_quota_refresh"):
        originals["schedule_quota_refresh"] = module.schedule_quota_refresh
        module.schedule_quota_refresh = lambda provider, refresh, **kwargs: None
    for name, sandboxed in _redirect(home, agentcat_home).items():
        if not hasattr(module, name):
            continue  # constant renamed or removed upstream; nothing to redirect
        originals[name] = getattr(module, name)
        setattr(module, name, sandboxed)
    if hasattr(module, "_HOME_CANDIDATES_KEY"):
        module._HOME_CANDIDATES_KEY = None
        module._HOME_CANDIDATES_SCANNED = False
        module._HOME_USAGE_CURSORS.clear()
    if hasattr(module, "_ACTIVITY_LAST_GOOD"):
        module._ACTIVITY_LAST_GOOD = None
    assert_sandboxed(module, home, agentcat_home)
    return originals


def restore_module_paths(module, originals: dict) -> None:
    for name, value in originals.items():
        if name == "_sandbox_env_patch":
            value.stop()
        else:
            setattr(module, name, value)

    if _ANTIGRAVITY_KEYCHAIN_ATTEMPTS:
        raise AssertionError("a test attempted a real Antigravity Keychain read")


def block_network(module):
    """Context manager that makes every outbound HTTP call fail immediately.

    Sandboxing the paths also removes the real pricing / live-limit caches, so
    code that would normally serve from cache starts reaching for the network
    and each provider burns its full timeout. The connector already degrades
    gracefully on a failed request, so failing fast is both faster and a
    truer unit test than depending on the developer's connectivity.
    """
    from unittest.mock import patch

    return patch.object(
        module.urllib.request,
        "urlopen",
        side_effect=OSError("network disabled in tests"),
    )


def assert_sandboxed(module, home: Path, agentcat_home: Path) -> None:
    """Fail if any module-level Path still points outside the sandbox.

    Catches the case this file exists to prevent: a new path constant lands
    upstream, no test redirects it, and the suite silently starts reading and
    writing the developer's live install.
    """
    allowed = (str(home), str(agentcat_home))
    leaked = []
    for name in dir(module):
        if name.startswith("__") or not name.isupper():
            continue
        value = getattr(module, name, None)
        if isinstance(value, Path) and not str(value).startswith(allowed):
            leaked.append(f"{name}={value}")
    if leaked:
        raise AssertionError(
            "module paths escape the test sandbox (add them to tests/sandbox.py): "
            + ", ".join(sorted(leaked))
        )
