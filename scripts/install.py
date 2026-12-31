#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from agentcat_backup_retention import compact_old_backups


HOME = Path.home()
AGENTCAT_HOME = HOME / ".agentcat"
BACKUPS_DIR = AGENTCAT_HOME / "backups"
LOCAL_BIN = HOME / ".local" / "bin"
IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
BIN_PATH = LOCAL_BIN / ("agentcat.cmd" if IS_WINDOWS else "agentcat")
PLIST_PATH = HOME / "Library" / "LaunchAgents" / "com.trappist.agentcatd.plist"
LABEL = "com.trappist.agentcatd"
# No ThrottleInterval: `launchctl kickstart -k` blocks until launchd respawns
# the job, and launchd delays that respawn by ThrottleInterval. With 30 s the
# install step took ~29 s and the auto-update installer's 30 s budget expired,
# rolling every Mac back (real-Mac 26.41.0 verification, 2026-10-08). launchd's
# 10 s default already spaces KeepAlive restarts after a bind failure.
WINDOWS_TASK_NAME = "AgentCatD"
WINDOWS_RUN_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_RUN_VALUE = "AgentCatD"
WINDOWS_LEGACY_STARTUP_SCRIPT = (
    Path(os.environ.get("APPDATA", HOME / "AppData" / "Roaming"))
    / "Microsoft"
    / "Windows"
    / "Start Menu"
    / "Programs"
    / "Startup"
    / "AgentCatD.vbs"
)
# Hidden sign-in launcher (agent-cat-releases#46). Same path and contents the
# Windows app writes when it repairs a visible launch, so the app finds nothing
# to repair and its uninstaller deletes this file by name.
WINDOWS_HIDDEN_LAUNCHER_NAME = "AgentCatD.vbs"
GEMINI_TELEMETRY = AGENTCAT_HOME / "gemini" / "telemetry.log"
ANTIGRAVITY_TELEMETRY = AGENTCAT_HOME / "gemini" / "antigravity-telemetry.log"
CODEX_BEGIN = "# agentcat-connectors:begin"
CODEX_END = "# agentcat-connectors:end"


def log(message: str) -> None:
    print(f"[agentcat] {message}")


def timestamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def run(args: List[str], check: bool = False) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "check": check,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(args, **kwargs)


def mkdirs() -> None:
    AGENTCAT_HOME.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS and not IS_LINUX:
        PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    GEMINI_TELEMETRY.parent.mkdir(parents=True, exist_ok=True)


def backup(path: Path, backup_dir: Path) -> Optional[Path]:
    if not path.exists() and not path.is_symlink():
        return None
    backup_path = backup_dir / path.name
    if backup_path.exists():
        backup_path = backup_dir / f"{path.name}.{timestamp()}"
    if path.is_dir() and not path.is_symlink():
        shutil.copytree(path, backup_path)
    else:
        shutil.copy2(path, backup_path, follow_symlinks=False)
    return backup_path


def read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


# On Windows os.replace fails with PermissionError while another process holds
# the target open without FILE_SHARE_DELETE. Claude Code, editors, antivirus and
# the indexer do this briefly and often, and one such hit used to abort the whole
# connector install (so the app kept an old connector). Retry for ~3 seconds.
REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0)


def replace_with_retry(tmp: Path, path: Path, delays=REPLACE_RETRY_DELAYS, sleep=time.sleep) -> None:
    for delay in (*delays, None):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if delay is None or not IS_WINDOWS:
                raise
            sleep(delay)


def write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    try:
        replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def ensure_windows_user_path() -> None:
    if not IS_WINDOWS:
        return
    current_parts = [part.strip().lower() for part in os.environ.get("PATH", "").split(os.pathsep)]
    if str(LOCAL_BIN).lower() in current_parts:
        return
    script = f"""
$bin = {json.dumps(str(LOCAL_BIN))}
$path = [Environment]::GetEnvironmentVariable('Path', 'User')
if ([string]::IsNullOrWhiteSpace($path)) {{
  [Environment]::SetEnvironmentVariable('Path', $bin, 'User')
}} else {{
  $parts = $path -split ';' | Where-Object {{ $_ }}
  if (($parts | ForEach-Object {{ $_.Trim().ToLowerInvariant() }}) -notcontains $bin.ToLowerInvariant()) {{
    [Environment]::SetEnvironmentVariable('Path', ($path.TrimEnd(';') + ';' + $bin), 'User')
  }}
}}
"""
    result = run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script])
    if result.returncode == 0:
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(LOCAL_BIN)
        log(f"added {LOCAL_BIN} to the user PATH; open a new terminal if this shell cannot find agentcat")
    else:
        log(f"could not update user PATH automatically: {result.stderr.strip()}")


def _windows_shim_path(target: Path) -> str:
    """Render `target` as a path string suitable for embedding inside a
    Windows `.cmd` shim. Paths under the user's HOME are rewritten to use
    `%USERPROFILE%` so the shim body stays ASCII even when the username
    contains non-ASCII characters. See the encoding comment in
    `install_binary` for the underlying cmd.exe codepage issue.
    """
    try:
        rel = target.relative_to(HOME)
    except ValueError:
        return str(target)
    rel_str = str(rel).replace("/", "\\")
    return "%USERPROFILE%\\" + rel_str if rel_str else "%USERPROFILE%"


def install_binary(repo_dir: Path, backup_dir: Path) -> None:
    src = repo_dir / "bin" / "agentcat"
    if not src.exists():
        raise FileNotFoundError(src)
    mode = src.stat().st_mode
    src.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    if IS_WINDOWS:
        if BIN_PATH.exists() or BIN_PATH.is_symlink():
            backup_path = backup(BIN_PATH, backup_dir)
            BIN_PATH.unlink()
            if backup_path:
                log(f"backed up existing {BIN_PATH} to {backup_path}")
        # cmd.exe parses .cmd files using the active OEM codepage (e.g. CP949
        # on Korean Windows). Baking an absolute path with non-ASCII characters
        # (Korean/Japanese/Chinese username) into the shim makes cmd mis-decode
        # the bytes and pass Python a mojibake path it can't open
        # ([Errno 22] Invalid argument). Resolve paths at runtime via
        # %USERPROFILE% so the shim body stays ASCII regardless of username.
        script_ref = _windows_shim_path(src)
        home_ref = _windows_shim_path(AGENTCAT_HOME)
        pinned_lines = []
        if sys.executable:
            python_ref = _windows_shim_path(Path(sys.executable))
            pinned_lines = [
                f'if exist "{python_ref}" (',
                f'  "{python_ref}" "{script_ref}" %*',
                '  goto :eof',
                ')',
            ]
        shim = "\r\n".join([
            "@echo off",
            f'set "AGENTCAT_HOME={home_ref}"',
            *pinned_lines,
            'where py >nul 2>nul',
            'if %ERRORLEVEL% EQU 0 (',
            f'  py -3 "{script_ref}" %*',
            ') else (',
            f'  python "{script_ref}" %*',
            ')',
            "",
        ])
        # Path.write_text(newline=) needs Python 3.10; Windows installs on 3.9
        # failed here (caught by the update-survival test, 2026-10-03).
        with open(BIN_PATH, "w", encoding="utf-8", newline="") as handle:
            handle.write(shim)
        ensure_windows_user_path()
        log(f"installed {BIN_PATH}")
        return

    if BIN_PATH.exists() or BIN_PATH.is_symlink():
        if BIN_PATH.is_symlink() or BIN_PATH.resolve() == src.resolve():
            BIN_PATH.unlink()
        else:
            backup_path = backup(BIN_PATH, backup_dir)
            BIN_PATH.unlink()
            if backup_path:
                log(f"backed up existing {BIN_PATH} to {backup_path}")
    BIN_PATH.symlink_to(src)
    log(f"installed {BIN_PATH}")


_EPHEMERAL_CLAUDE_HOME_MARKERS = (
    "/orca/claude-profiles/",
    "/orca/claude-accounts/",
    "/orca/claude-runtime-home",
    "/.agentcat/managed-connection-profiles/",
    "/.agentcat/codex-connection-profiles/",
)


def _is_ephemeral_claude_config_dir(value: str) -> bool:
    normalized = value.replace("\\", "/").rstrip("/") + "/"
    return any(marker in normalized for marker in _EPHEMERAL_CLAUDE_HOME_MARKERS)


def _plist_escape(value: Any) -> str:
    import html as _html
    return _html.escape(str(value), quote=False)


def plist_text() -> str:
    env_entries = [
        ("AGENTCAT_HOME", str(AGENTCAT_HOME)),
        ("HOME", str(HOME)),
        ("PATH", f"{LOCAL_BIN}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
    ]
    # Preserve explicit user Claude config overrides, but never pin Codex or
    # ephemeral Orca/AgentCat multi-account session homes into launchd.
    for var in ("CLAUDE_CONFIG_DIR",):
        value = os.environ.get(var)
        if value and not _is_ephemeral_claude_config_dir(value):
            env_entries.append((var, value))
    env_xml = "\n".join(
        f"    <key>{_plist_escape(key)}</key>\n    <string>{_plist_escape(value)}</string>"
        for key, value in env_entries
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{_plist_escape(LABEL)}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{_plist_escape(BIN_PATH)}</string>
    <string>daemon</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>{_plist_escape(AGENTCAT_HOME)}/agentcatd.out.log</string>
  <key>StandardErrorPath</key>
  <string>{_plist_escape(AGENTCAT_HOME)}/agentcatd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict>
{env_xml}
  </dict>
</dict>
</plist>
"""


def daemon_health() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/healthz", timeout=1.0) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def start_windows_daemon() -> None:
    if daemon_health():
        log("agentcatd is already running")
        return
    stdout = (AGENTCAT_HOME / "agentcatd.out.log").open("ab")
    stderr = (AGENTCAT_HOME / "agentcatd.err.log").open("ab")
    subprocess.Popen(
        [str(BIN_PATH), "daemon"],
        cwd=str(HOME),
        stdout=stdout,
        stderr=stderr,
        creationflags=CREATE_NO_WINDOW,
    )
    log("started agentcatd")


def stop_windows_daemon() -> None:
    script = r"""
$ErrorActionPreference = 'SilentlyContinue'
Get-CimInstance Win32_Process |
  Where-Object {
    $line = [string]$_.CommandLine
    $_.ProcessId -ne $PID -and
      $line.ToLowerInvariant().Contains('agentcat') -and
      $line.ToLowerInvariant().Contains('daemon')
  } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
"""
    run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script])


def remove_windows_run_entry() -> None:
    result = run(
        [
            "reg.exe",
            "delete",
            WINDOWS_RUN_KEY,
            "/v",
            WINDOWS_RUN_VALUE,
            "/f",
        ]
    )
    if result.returncode == 0:
        log(f"removed Windows startup entry {WINDOWS_RUN_VALUE}")


def remove_legacy_windows_startup_script() -> None:
    if WINDOWS_LEGACY_STARTUP_SCRIPT.exists():
        WINDOWS_LEGACY_STARTUP_SCRIPT.unlink()
        log(f"removed legacy Windows startup script {WINDOWS_LEGACY_STARTUP_SCRIPT}")


def windows_hidden_launcher_path() -> Path:
    return AGENTCAT_HOME / WINDOWS_HIDDEN_LAUNCHER_NAME


def windows_hidden_launcher_script(bin_path: Path) -> str:
    """VBScript that starts `<agentcat.cmd> daemon` with window style 0.

    A logon task or Run value that launches `cmd.exe` directly opens a console
    window at every sign-in that stays open for the daemon's lifetime. WSH runs
    the shim hidden, and the shim's py/python child inherits the hidden console.
    """
    return (
        'Set shell = CreateObject("WScript.Shell")\r\n'
        f'WScript.Quit shell.Run("""{bin_path}"" daemon", 0, True)\r\n'
    )


def write_windows_hidden_launcher() -> Path:
    path = windows_hidden_launcher_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # UTF-16 LE with BOM: Windows Script Host decodes it reliably, including
    # a profile path with non-ASCII characters.
    path.write_bytes(b"\xff\xfe" + windows_hidden_launcher_script(BIN_PATH).encode("utf-16-le"))
    return path


def windows_startup_command(launcher: str) -> str:
    # //B suppresses WSH error dialogs (e.g. a missing shim) at sign-in.
    return f'wscript.exe //B //NoLogo "{launcher}"'


def remove_windows_hidden_launcher() -> None:
    path = windows_hidden_launcher_path()
    if path.exists():
        path.unlink()
        log(f"removed Windows startup launcher {path}")


WSH_SETTINGS_KEY = r"Software\Microsoft\Windows Script Host\Settings"


def _wsh_disabled_by_policy() -> bool:
    """True when Windows Script Host is switched off (Settings value Enabled = 0).

    Either hive counts: an administrator's HKLM switch or the user's own HKCU
    one. Erring towards "disabled" only costs the hidden window.
    """
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return False
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, WSH_SETTINGS_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, "Enabled")
        except OSError:
            continue
        if str(value).strip() == "0":
            return True
    return False


def windows_script_host_available() -> bool:
    """wscript.exe exists and WSH is not disabled, so the hidden launcher can run."""
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    wscript = Path(system_root) / "System32" / "wscript.exe"
    if not wscript.is_file() and not shutil.which("wscript.exe"):
        return False
    return not _wsh_disabled_by_policy()


def windows_console_startup_command(shim: str) -> str:
    """The pre-#46 launch: works without WSH but shows a console window."""
    return f'cmd.exe /d /c ""{shim}" daemon"'


def load_windows_daemon() -> None:
    if windows_script_host_available():
        launcher = write_windows_hidden_launcher()
        task_command = windows_startup_command(str(launcher))
        # REG_EXPAND_SZ + %USERPROFILE% keeps the value ASCII for any username.
        run_command = windows_startup_command(_windows_shim_path(launcher))
    else:
        # Without Windows Script Host the hidden launcher would never start the
        # daemon at all; a visible console window is the lesser problem.
        log("Windows Script Host is unavailable or disabled; agentcatd will start in a console window")
        remove_windows_hidden_launcher()
        task_command = windows_console_startup_command(str(BIN_PATH))
        run_command = windows_console_startup_command(_windows_shim_path(BIN_PATH))
    result = run(
        [
            "schtasks.exe",
            "/Create",
            "/TN",
            WINDOWS_TASK_NAME,
            "/SC",
            "ONLOGON",
            "/TR",
            task_command,
            "/F",
        ]
    )
    if result.returncode == 0:
        log(f"registered Windows startup task {WINDOWS_TASK_NAME}")
        remove_windows_run_entry()
        # wscript waits for the hidden child and forwards its exit status, so
        # Task Scheduler can detect a failure instead of seeing a successful
        # launcher exit while the actual daemon has already died.
        policy = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference='Stop'; $settings=New-ScheduledTaskSettingsSet "
            "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) "
            "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew; "
            "Set-ScheduledTask -TaskName 'AgentCatD' -Settings $settings | Out-Null"])
        if policy.returncode != 0:
            log("Windows task restart policy could not be configured; startup registration was retained")
    else:
        task_error = result.stderr.strip() or f"exit code {result.returncode}"
        log(f"Windows startup task registration failed: {task_error}")
        fallback = run(
            [
                "reg.exe",
                "add",
                WINDOWS_RUN_KEY,
                "/v",
                WINDOWS_RUN_VALUE,
                "/t",
                "REG_EXPAND_SZ",
                "/d",
                run_command,
                "/f",
            ]
        )
        if fallback.returncode != 0:
            fallback_error = fallback.stderr.strip() or f"exit code {fallback.returncode}"
            raise RuntimeError(
                "Could not register agentcatd for Windows startup. "
                f"Scheduled Task: {task_error}; HKCU Run: {fallback_error}"
            )
        log(f"registered Windows startup entry {WINDOWS_RUN_VALUE}")
    remove_legacy_windows_startup_script()
    stop_windows_daemon()
    start_windows_daemon()


def unload_windows_daemon() -> None:
    run(["schtasks.exe", "/End", "/TN", WINDOWS_TASK_NAME])
    run(["schtasks.exe", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"])
    remove_windows_run_entry()
    stop_windows_daemon()
    remove_legacy_windows_startup_script()
    remove_windows_hidden_launcher()


LINUX_SYSTEMD_UNIT = "agentcatd.service"


def linux_daemon_pattern() -> str:
    return f"{re.escape(str(BIN_PATH))} daemon"


def linux_systemd_unit_exists() -> bool:
    # The installer never writes this unit; users who keep agentcatd under
    # systemd --user get it restarted there instead of a detached copy.
    try:
        return run(["systemctl", "--user", "cat", LINUX_SYSTEMD_UNIT]).returncode == 0
    except OSError:
        return False


def unload_linux_daemon() -> None:
    if linux_systemd_unit_exists():
        run(["systemctl", "--user", "stop", LINUX_SYSTEMD_UNIT])
    run(["pkill", "-f", linux_daemon_pattern()])
    # Wait for the old daemon to release 127.0.0.1:8765 before a new one binds.
    for _ in range(40):
        if run(["pgrep", "-f", linux_daemon_pattern()]).returncode != 0:
            break
        time.sleep(0.05)


def load_linux_daemon() -> None:
    unload_linux_daemon()
    if linux_systemd_unit_exists():
        result = run(["systemctl", "--user", "start", LINUX_SYSTEMD_UNIT])
        if result.returncode == 0:
            log(f"restarted systemd user unit {LINUX_SYSTEMD_UNIT}")
            return
        log(f"systemd user unit start failed: {result.stderr.strip()}")
    # No init-system registration: the daemon runs for the current login
    # session, detached from the installer.
    with (AGENTCAT_HOME / "agentcatd.out.log").open("ab") as stdout, (
        AGENTCAT_HOME / "agentcatd.err.log"
    ).open("ab") as stderr:
        subprocess.Popen(
            [str(BIN_PATH), "daemon"],
            cwd=str(HOME),
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
    log("started agentcatd")


def unload_launch_agent() -> None:
    if IS_WINDOWS:
        unload_windows_daemon()
        return
    if IS_LINUX:
        unload_linux_daemon()
        return
    uid = os.getuid()
    service_target = f"gui/{uid}/{LABEL}"
    result = run(["launchctl", "bootout", service_target])
    if result.returncode != 0:
        # Older launchctl variants only accept the plist path. Keep both
        # fallbacks, but prefer the label so a replaced plist cannot leave the
        # previous daemon registered and serving an old connector version.
        run(["launchctl", "bootout", f"gui/{uid}", str(PLIST_PATH)])
        run(["launchctl", "unload", str(PLIST_PATH)])

    # bootout is asynchronous on some macOS releases. Do not bootstrap the new
    # service until launchd has actually forgotten the previous registration.
    for _ in range(40):
        if run(["launchctl", "print", service_target]).returncode != 0:
            break
        time.sleep(0.05)


def load_launch_agent() -> None:
    if IS_WINDOWS:
        load_windows_daemon()
        return
    if IS_LINUX:
        load_linux_daemon()
        return
    uid = os.getuid()
    service_target = f"gui/{uid}/{LABEL}"
    unload_launch_agent()
    PLIST_PATH.write_text(plist_text(), encoding="utf-8")
    result = run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST_PATH)])
    if result.returncode == 0:
        run(["launchctl", "enable", service_target])
    else:
        fallback = run(["launchctl", "load", "-w", str(PLIST_PATH)])
        if fallback.returncode != 0:
            error = fallback.stderr.strip() or result.stderr.strip()
            raise RuntimeError(f"LaunchAgent load failed: {error}")

    # A KeepAlive service can race the source-directory swap and briefly
    # respawn from the previous script inode. Force one final restart after the
    # new symlink and plist are in place so the live daemon matches the archive.
    restarted = run(["launchctl", "kickstart", "-k", service_target])
    if restarted.returncode != 0:
        raise RuntimeError(f"LaunchAgent restart failed: {restarted.stderr.strip()}")
    log(f"loaded LaunchAgent {LABEL}")


def agentcat_shell_command(*args: str) -> str:
    command = str(BIN_PATH)
    if IS_WINDOWS:
        command = f'"{command}"'
    return " ".join([command, *args])


def toml_string(value: Path | str) -> str:
    return json.dumps(str(value))


# These fire after every tool call and only record state, so Claude Code must not
# wait for them. The rest stay synchronous: they fire rarely, and SessionEnd
# could be cut off when the session exits.
ASYNC_CLAUDE_HOOK_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})


def ensure_claude_hook(settings: Dict[str, Any], event_name: str) -> None:
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        settings["hooks"] = hooks
    entries = hooks.setdefault(event_name, [])
    if not isinstance(entries, list):
        entries = []
        hooks[event_name] = entries

    command = agentcat_shell_command("claude-hook", "--event", event_name)
    # Compare decoded values: JSON escapes Windows backslashes and quotes, so
    # searching its serialized form never matched the actual command. Collapse
    # only exact copies, keeping other commands and group options unchanged.
    found = False
    deduplicated = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            deduplicated.append(entry)
            continue
        retained = []
        removed = False
        for hook in entry["hooks"]:
            matches = (isinstance(hook, dict) and hook.get("type") == "command"
                       and hook.get("command") == command)
            if matches and found:
                removed = True
                continue
            if matches:
                found = True
                if event_name in ASYNC_CLAUDE_HOOK_EVENTS:
                    # Upgrades older installs; an explicit user choice stays.
                    hook.setdefault("async", True)
            retained.append(hook)
        if not removed:
            deduplicated.append(entry)
        elif retained:
            deduplicated.append({**entry, "hooks": retained})
    entries[:] = deduplicated
    if found:
        return

    hook = {"type": "command", "command": command, "timeout": 5}
    if event_name in ASYNC_CLAUDE_HOOK_EVENTS:
        hook["async"] = True
    entries.append({"matcher": "", "hooks": [hook]})


def remove_agentcat_status_line(settings: Dict[str, Any]) -> bool:
    status_line = settings.get("statusLine")
    if isinstance(status_line, dict) and "agentcat" in str(status_line.get("command", "")).lower():
        settings.pop("statusLine", None)
        return True
    return False


def install_claude_settings(backup_dir: Path) -> None:
    path = HOME / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup_path = backup(path, backup_dir)
        if backup_path:
            log(f"backed up Claude settings to {backup_path}")
    try:
        settings = read_json(path)
    except Exception as exc:
        log(f"skipped Claude settings, invalid JSON: {exc}")
        return

    removed_status_line = remove_agentcat_status_line(settings)
    for event_name in ("SessionStart", "UserPromptSubmit", "Stop", "PermissionRequest",
                       "Notification", "PostToolUse", "PostToolUseFailure", "SessionEnd"):
        ensure_claude_hook(settings, event_name)
    write_json(path, settings)
    if removed_status_line:
        log("removed Agent Cat Claude statusLine and patched hooks")
    else:
        log("patched Claude Code hooks")


def install_google_cli_settings(backup_dir: Path, *, path: Path, telemetry_path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup_path = backup(path, backup_dir)
        if backup_path:
            log(f"backed up {label} settings to {backup_path}")
    try:
        settings = read_json(path)
    except Exception as exc:
        log(f"skipped {label} settings, invalid JSON: {exc}")
        return

    telemetry = settings.get("telemetry")
    if not isinstance(telemetry, dict):
        telemetry = {}
    telemetry.update(
        {
            "enabled": True,
            "target": "local",
            "outfile": str(telemetry_path),
            "logPrompts": False,
        }
    )
    settings["telemetry"] = telemetry
    write_json(path, settings)
    log(f"enabled {label} local telemetry")


def install_gemini_settings(backup_dir: Path) -> None:
    install_google_cli_settings(
        backup_dir,
        path=HOME / ".gemini" / "settings.json",
        telemetry_path=GEMINI_TELEMETRY,
        label="Gemini",
    )
    # Antigravity bills server-side and ignores the local telemetry sub-keys; the
    # `enabled` boolean can flip its server-side telemetry, so we never write the
    # telemetry block into antigravity-cli/settings.json.


def remove_managed_block(text: str) -> str:
    pattern = re.compile(rf"\n?{re.escape(CODEX_BEGIN)}.*?{re.escape(CODEX_END)}\n?", re.DOTALL)
    return pattern.sub("\n", text).strip() + "\n"


def install_codex_config(backup_dir: Path) -> None:
    path = HOME / ".codex" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup_path = backup(path, backup_dir)
        if backup_path:
            log(f"backed up Codex config to {backup_path}")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    text_without_block = remove_managed_block(text) if CODEX_BEGIN in text else text

    if re.search(r"(?m)^\s*notify\s*=", text_without_block):
        path.write_text(text_without_block, encoding="utf-8")
        log("Codex notify already exists; skipped notify patch, local SQLite usage still works")
        return

    block = f"{CODEX_BEGIN}\nnotify = [{toml_string(BIN_PATH)}, \"codex-notify\"]\n{CODEX_END}\n"
    new_text = text_without_block.rstrip() + "\n\n" + block
    path.write_text(new_text.lstrip(), encoding="utf-8")
    log("patched Codex notify hook")


def remove_agentcat_claude_settings(backup_dir: Path) -> None:
    path = HOME / ".claude" / "settings.json"
    if not path.exists():
        return
    backup(path, backup_dir)
    try:
        settings = read_json(path)
    except Exception as exc:
        log(f"skipped Claude cleanup, invalid JSON: {exc}")
        return

    remove_agentcat_status_line(settings)

    hooks = settings.get("hooks")
    if isinstance(hooks, dict):
        for event_name in list(hooks.keys()):
            entries = hooks.get(event_name)
            if isinstance(entries, list):
                filtered = [entry for entry in entries if "agentcat" not in json.dumps(entry)]
                if filtered:
                    hooks[event_name] = filtered
                else:
                    hooks.pop(event_name, None)
        if not hooks:
            settings.pop("hooks", None)
    write_json(path, settings)
    log("removed Agent Cat Claude settings")


def remove_agentcat_google_cli_settings(backup_dir: Path, *, path: Path, label: str) -> None:
    if not path.exists():
        return
    backup(path, backup_dir)
    try:
        settings = read_json(path)
    except Exception as exc:
        log(f"skipped {label} cleanup, invalid JSON: {exc}")
        return
    telemetry = settings.get("telemetry")
    if isinstance(telemetry, dict) and str(telemetry.get("outfile", "")).startswith(str(AGENTCAT_HOME)):
        settings.pop("telemetry", None)
        write_json(path, settings)
        log(f"removed Agent Cat {label} telemetry settings")


def remove_agentcat_gemini_settings(backup_dir: Path) -> None:
    remove_agentcat_google_cli_settings(
        backup_dir,
        path=HOME / ".gemini" / "settings.json",
        label="Gemini",
    )
    remove_agentcat_google_cli_settings(
        backup_dir,
        path=HOME / ".gemini" / "antigravity-cli" / "settings.json",
        label="Antigravity CLI",
    )


def remove_agentcat_codex_config(backup_dir: Path) -> None:
    path = HOME / ".codex" / "config.toml"
    if not path.exists():
        return
    backup(path, backup_dir)
    text = path.read_text(encoding="utf-8")
    if CODEX_BEGIN in text:
        path.write_text(remove_managed_block(text), encoding="utf-8")
        log("removed Agent Cat Codex config block")


def install(repo_dir: Path) -> int:
    mkdirs()
    backup_dir = BACKUPS_DIR / timestamp()
    backup_dir.mkdir(parents=True, exist_ok=True)

    install_binary(repo_dir, backup_dir)
    load_launch_agent()
    install_claude_settings(backup_dir)
    install_gemini_settings(backup_dir)
    install_codex_config(backup_dir)

    # A full snapshot can scan years of provider logs and hold the installer
    # open for minutes. Version is the bounded installation smoke test; the
    # public-channel installer separately validates the live daemon endpoint.
    result = run([str(BIN_PATH), "version", "--json"])
    if result.stdout.strip():
        print(result.stdout.rstrip())
    if result.returncode != 0:
        raise RuntimeError(f"connector version check failed: {result.stderr.strip()}")

    log(f"backups stored in {backup_dir}")
    try:
        compact_old_backups(BACKUPS_DIR, r"(?:repair-|uninstall-)?\d{8}-\d{6}(?:-\d+)?")
    except (OSError, ValueError):
        log("older backups retained because archive compaction did not finish")
    log("done. Run: agentcat snapshot")
    return 0


def repair(repo_dir: Path) -> int:
    """Explicit local configuration repair; never log in or update a binary."""
    mkdirs()
    backup_dir = BACKUPS_DIR / f"repair-{timestamp()}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    install_claude_settings(backup_dir)
    install_gemini_settings(backup_dir)
    install_codex_config(backup_dir)
    if IS_WINDOWS:
        restarted = run(["schtasks.exe", "/Run", "/TN", WINDOWS_TASK_NAME])
    elif sys.platform == "darwin":
        restarted = run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"])
    else:
        # There is no supported Linux service registration to mutate.
        return 0
    if restarted.returncode != 0:
        raise RuntimeError("daemon_restart_failed")
    return 0


def uninstall(repo_dir: Path, purge: bool = False) -> int:
    mkdirs()
    backup_dir = BACKUPS_DIR / f"uninstall-{timestamp()}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    unload_launch_agent()
    if not IS_WINDOWS and PLIST_PATH.exists():
        backup(PLIST_PATH, backup_dir)
        PLIST_PATH.unlink()
        log(f"removed {PLIST_PATH}")

    if BIN_PATH.exists() or BIN_PATH.is_symlink():
        backup(BIN_PATH, backup_dir)
        BIN_PATH.unlink()
        log(f"removed {BIN_PATH}")

    remove_agentcat_claude_settings(backup_dir)
    remove_agentcat_gemini_settings(backup_dir)
    remove_agentcat_codex_config(backup_dir)

    if purge and AGENTCAT_HOME.exists():
        shutil.rmtree(AGENTCAT_HOME)
        log(f"purged {AGENTCAT_HOME}")
    else:
        log(f"local data retained in {AGENTCAT_HOME}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-dir", default=str(Path(__file__).resolve().parents[1]))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("install")
    subparsers.add_parser("repair")
    uninstall_parser = subparsers.add_parser("uninstall")
    uninstall_parser.add_argument("--purge", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    # Older daemons start updates in their own process group. Escape before
    # bootout terminates that group; setsid preserves inherited log descriptors.
    if os.name == "posix":
        try:
            os.setsid()
        except OSError:
            # Already a session/process-group leader (including PermissionError).
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_dir = Path(args.repo_dir).expanduser().resolve()
    if args.command == "install":
        return install(repo_dir)
    if args.command == "repair":
        return repair(repo_dir)
    if args.command == "uninstall":
        return uninstall(repo_dir, purge=bool(getattr(args, "purge", False)))
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
