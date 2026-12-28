"""Ask each installed agent CLI, per home, which account it is and how much
quota is left — the same answer its own /status or /usage prints.

Every probe is read-only toward the CLI's home:
- Codex: the official app-server (`account/read`, `account/rateLimits/read`)
  with CODEX_HOME set to the home.
- Claude: `claude -p /usage --no-session-persistence` with CLAUDE_CONFIG_DIR
  for non-default homes; identity from that home's own `oauthAccount`.
- Claude accounts signed in only inside Orca: Orca's own `account list --json`.
  Orca already read those numbers; nothing signs in or refreshes on its behalf.
- Grok / Kimi: the CLI's own stored access token against the provider's usage
  endpoint. An expired token is reported, never refreshed: refreshing would
  rotate the credential the CLI itself relies on.

Results carry no filesystem paths; homes are keyed by an opaque hash.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

HOME = Path((os.environ.get("USERPROFILE") if os.name == "nt" else None)
            or os.environ.get("HOME") or os.path.expanduser("~"))
CLAUDE_USAGE_TIMEOUT_SECONDS = 60
CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS = 20
# Failures that say nothing about the account: the machine was too busy, or the
# answer was not usable this time.
TRANSIENT_REASONS = frozenset((
    "cli_timeout", "cli_failed", "usage_unavailable", "usage_unparsed", "home_scan_incomplete",
))
LAST_GOOD_MAX_AGE_SECONDS = 86400
_EMAIL_RE = re.compile(r"^[^@\s]{1,128}@[^@\s]{1,253}$")
# `Current week (all models): 51% used · day 5 of 7 · resets Dec 31 at 10am (Asia/Seoul)`
# The CLI adds and drops the middle parts between releases. Only the percentage
# and the part that starts with `resets` are read; requiring the exact line hid
# the all-models limit of every account from 2026-12 on, and the app then showed
# the Fable-only limit in its place.
_CLAUDE_LINE_RE = re.compile(
    r"^\s*Current (session|week)(?: \(([^)]+)\))?:\s*(\d{1,3}(?:\.\d+)?)% used\b(.*)$",
    re.IGNORECASE,
)
_CLAUDE_RESET_PART_RE = re.compile(r"^resets\s+(.+)$", re.IGNORECASE)
# Claude prints `Sep 24 at 11:10pm`, `Sep 26, 4:09pm`, `Jan 1, 2027 at 4pm` (a
# reset in another year) or a bare `4pm` for a reset later today, each
# optionally followed by `(Zone/Name)`.
_CLAUDE_RESET_RE = re.compile(
    r"^(?:([A-Z][a-z]{2})\s+(\d{1,2})(?:,?\s+(\d{4}))?(?:\s+at\s+|\s*,\s*))?"
    r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*(?:\(([^)]+)\))?$",
    re.IGNORECASE,
)
# Without a subscription login `/usage` still exits 0, but prints the cost of
# this (empty) session instead of the plan limits.
_CLAUDE_COST_SUMMARY_RE = re.compile(r"^\s*(?:Total|Estimated) cost:", re.IGNORECASE | re.MULTILINE)


def home_key(home: Path) -> str:
    return hashlib.sha256(str(Path(home).expanduser()).encode("utf-8")).hexdigest()[:16]


def _email(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and _EMAIL_RE.match(value.strip()) else None


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def parse_claude_reset(text: str, now: Optional[dt.datetime] = None) -> Optional[int]:
    """`Sep 24 at 11:10pm (Asia/Seoul)` / `Jan 1, 2027 at 4pm` / `4pm` -> epoch seconds.

    A date without a year, or a time without a date, is its next occurrence."""
    match = _CLAUDE_RESET_RE.match(text.strip())
    if not match:
        return None
    month_name, day, year, hour, minute, meridiem, zone_name = match.groups()
    try:
        month = dt.datetime.strptime(month_name.title(), "%b").month if month_name else None
        hour24 = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
        tz: dt.tzinfo = dt.timezone.utc
        if zone_name:
            try:
                from zoneinfo import ZoneInfo

                tz = ZoneInfo(zone_name)
            except (ImportError, KeyError, ValueError, OSError):
                # No tz database (Windows without tzdata). Claude prints the
                # machine's own zone, so the local offset is the right fallback.
                tz = now.tzinfo if now is not None and now.tzinfo is not None else dt.datetime.now().astimezone().tzinfo
        now = now or dt.datetime.now(tz)
        now = now.astimezone(tz)
        if month is None:
            candidate = now.replace(hour=hour24, minute=int(minute or 0), second=0, microsecond=0)
            # A time-only reset is always ahead of now; an earlier hour means tomorrow.
            if candidate <= now:
                candidate += dt.timedelta(days=1)
            return int(candidate.timestamp())
        candidate = dt.datetime(int(year) if year else now.year, month, int(day),
                                hour24, int(minute or 0), tzinfo=tz)
        # A reset is always ahead; a date that already passed belongs to next year.
        if not year and candidate < now - dt.timedelta(days=1):
            candidate = candidate.replace(year=now.year + 1)
        return int(candidate.timestamp())
    except (ValueError, KeyError, OSError):
        return None


def parse_claude_usage(text: str, now: Optional[dt.datetime] = None) -> List[Dict[str, Any]]:
    windows: List[Dict[str, Any]] = []
    for line in text.splitlines():
        match = _CLAUDE_LINE_RE.match(line)
        if not match:
            continue
        span, scope, percent, details = match.groups()
        parts = (_CLAUDE_RESET_PART_RE.match(part.strip()) for part in details.split("·"))
        reset = next((part.group(1) for part in parts if part), None)
        used = _clamp(float(percent))
        is_session = span.lower() == "session"
        scope_text = (scope or "").strip()
        all_models = not scope_text or scope_text.lower() == "all models"
        if is_session:
            window_id, label, mins = "claude:5h", "5h", 300
        elif all_models:
            window_id, label, mins = "claude:7d", "7d", 10080
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", scope_text.lower()).strip("-") or "model"
            window_id, label, mins = f"claude:7d:{slug}", f"{scope_text} 7d", 10080
        windows.append({
            "id": window_id,
            "label": label,
            "windowDurationMins": mins,
            "usedPercent": used,
            "remainingPercent": 100.0 - used,
            "resetsAt": parse_claude_reset(reset, now) if reset else None,
            "model": None if (is_session or all_models) else scope_text,
            "primary": not is_session and all_models,
        })
    return windows


def claude_no_limits_reason(
    usage: str, executable: str, run: Callable[..., subprocess.CompletedProcess], options: Dict[str, Any]
) -> str:
    """Why `/usage` printed no limit line: the login ended, or the text changed.

    The CLI's own `auth status` decides, so an API-key home is never told to sign
    in. It is asked only after the cost summary, which older CLIs without that
    subcommand do not print."""
    if not _CLAUDE_COST_SUMMARY_RE.search(usage):
        return "usage_unparsed"
    try:
        completed = run([executable, "auth", "status"], timeout=CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS, **options)
        status = json.loads(completed.stdout or "")
    except (OSError, ValueError, subprocess.SubprocessError):
        return "usage_unparsed"
    signed_out = isinstance(status, dict) and status.get("loggedIn") is False
    return "cli_login_expired" if signed_out else "usage_unparsed"


def _claude_account_config(home: Path, default_home: Path) -> Path:
    # The default .claude home keeps account metadata beside it; alternate
    # config homes keep it inside. Resolve both from the selected home, without
    # consulting the daemon user's HOME/USERPROFILE or platform account database.
    home = Path(home)
    standard = home.parent / ".claude.json"
    return standard if home == Path(default_home) and standard.is_file() else home / ".claude.json"


def _signed_out(path: Path, identity: Callable[[Any], Any]) -> bool:
    """The login file is gone, or it was read in full and names nobody.

    A file that is locked or half written says nothing about the login."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return not identity(raw)


def claude_identity(home: Path, default_home: Path) -> Dict[str, Optional[str]]:
    config = _claude_account_config(home, default_home)
    try:
        raw = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"email": None, "accountID": None}
    return _claude_identity_from(raw)


def _claude_identity_from(raw: Any) -> Dict[str, Optional[str]]:
    account = raw.get("oauthAccount") if isinstance(raw, dict) else None
    if not isinstance(account, dict):
        return {"email": None, "accountID": None}
    account_id = account.get("accountUuid")
    return {
        "email": _email(account.get("emailAddress")),
        "accountID": account_id if isinstance(account_id, str) else None,
    }


def _result(provider: str, home: Path, **fields: Any) -> Dict[str, Any]:
    row = {
        "provider": provider,
        "homeKey": home_key(home),
        "email": None,
        "accountID": None,
        "plan": None,
        "status": "ok",
        "reason": None,
        "windows": [],
        "fetchedAt": int(time.time()),
    }
    row.update(fields)
    return row


def keep_last_good(row: Dict[str, Any], previous: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """One failed check must not make an account disappear.

    Returns the last good row of the same home with its original `fetchedAt`, so
    clients show the numbers as old, not as current. An ended login, another
    account in that home, a window that has reset since, and anything older than
    a day are never carried over."""
    if row.get("status") == "ok" or row.get("reason") not in TRANSIENT_REASONS or not isinstance(previous, dict):
        return row
    if previous.get("status") != "ok" or any(previous.get(k) != row.get(k) for k in ("provider", "homeKey")):
        return row
    if any(row.get(k) and previous.get(k) and row[k] != previous[k] for k in ("accountID", "email")):
        return row
    if row.get("signedOut") and (previous.get("accountID") or previous.get("email")):
        return row  # The home's own login file names nobody any more.
    now = time.time() if now is None else now
    fetched = previous.get("fetchedAt")
    if not isinstance(fetched, (int, float)) or not 0 <= now - fetched <= LAST_GOOD_MAX_AGE_SECONDS:
        return row
    windows = [w for w in previous.get("windows") or [] if isinstance(w, dict)]
    current = [w for w in windows if not (isinstance(w.get("resetsAt"), (int, float)) and w["resetsAt"] <= now)]
    if not current and not previous.get("balances"):
        return row
    kept = {**previous, "windows": current, "lastFailure": {"reason": row["reason"], "at": int(now)}}
    if len(current) < len(windows):
        kept.pop("rateLimitReached", None)  # The full window may be the one that reset.
    return kept


def _orca_claude_windows(quota: Dict[str, Any]) -> List[Dict[str, Any]]:
    windows: List[Dict[str, Any]] = []
    for name, window_id, label, minutes, model in (
        ("session", "claude:5h", "5h", 300, None),
        ("weekly", "claude:7d", "7d", 10080, None),
        ("fableWeekly", "claude:7d:fable", "Fable 7d", 10080, "Fable"),
    ):
        bucket = quota.get(name)
        # Reject a window whose meaning changed instead of relabelling it.
        if not isinstance(bucket, dict) or bucket.get("windowMinutes") != minutes:
            continue
        used, reset = _number(bucket.get("usedPercent")), _number(bucket.get("resetsAt"))
        if used is None or not 0 <= used <= 100:
            continue
        windows.append({
            "id": window_id, "label": label, "windowDurationMins": minutes,
            "usedPercent": used, "remainingPercent": 100.0 - used,
            "resetsAt": int(reset / 1000) if reset and 0 < reset < 1e14 else None,
            "model": model, "primary": name == "weekly",
        })
    return windows


def orca_claude_rows(payload: Any, default_home: Path, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """`orca account list --json` -> rows for the sign-ins Orca keeps in their own home.

    Orca gives each Claude sign-in a profile folder whose `projects` links back to
    the default home. Home discovery rightly leaves it out of usage counting, but
    it can be the only place the account is signed in: the default home then looks
    signed out while that very account is in use.

    The quota must name the profile it was read from. During an account switch it
    can still belong to the previous one."""
    result = payload.get("result") if isinstance(payload, dict) and payload.get("ok") is True else None
    claude = result.get("claude") if isinstance(result, dict) else None
    rates = result.get("rateLimits") if isinstance(result, dict) else None
    accounts = claude.get("accounts") if isinstance(claude, dict) else None
    if not isinstance(accounts, list) or not isinstance(rates, dict):
        raise ValueError("orca_account_list_invalid")
    now = time.time() if now is None else now
    quotas = [rates.get("claude")]
    inactive = rates.get("inactiveClaudeAccounts")
    quotas += [r.get("rateLimits") for r in (inactive if isinstance(inactive, list) else []) if isinstance(r, dict)]
    rows: List[Dict[str, Any]] = []
    for account in accounts:
        if not isinstance(account, dict) or account.get("managedAuthRuntime") != "host":
            continue
        account_id, raw_home = account.get("id"), account.get("home")
        if not isinstance(account_id, str) or not account_id or not isinstance(raw_home, str) or not raw_home:
            continue
        home = Path(raw_home)
        identity = claude_identity(home, default_home)
        email = _email(account.get("email"))
        if not email or (identity["email"] or "").lower() != email.lower():
            continue  # The folder does not hold the account Orca names.
        best: Optional[Dict[str, Any]] = None
        for quota in quotas:
            metadata = quota.get("usageMetadata") if isinstance(quota, dict) else None
            if not isinstance(metadata, dict) or metadata.get("authProvenance") != f"profile:{account_id}":
                continue
            updated = _number(quota.get("updatedAt"))
            windows = [w for w in _orca_claude_windows(quota) if not w.get("resetsAt") or w["resetsAt"] > now]
            if not windows or not updated or not now - LAST_GOOD_MAX_AGE_SECONDS <= updated / 1000 <= now + 60:
                continue
            if best is None or updated / 1000 > best["fetchedAt"]:
                # Orca's own check time: asking Orca again does not make it newer.
                best = {"windows": windows, "fetchedAt": int(updated / 1000)}
                if quota.get("error") or quota.get("status") != "ok":
                    # Numbers Orca kept through its own failed check.
                    best["lastFailure"] = {"reason": "usage_unavailable", "at": int(now)}
        fields = best or {"status": "error", "reason": "usage_unavailable"}
        rows.append(_result("claude", home, via="orca", **identity, **claude_account_details(home, default_home), **fields))
    return rows


def claude_api_billing_mode(home: Path) -> Optional[str]:
    """Detect API billing from this home's settings or explicit cloud flags.

    Return only the billing mode; credential values never enter probe results.
    """
    def from_env(source: Dict[str, Any], *, allow_keys: bool = True) -> Optional[str]:
        if str(source.get("CLAUDE_CODE_USE_BEDROCK") or "").strip() not in ("", "0", "false"):
            return "bedrock"
        if str(source.get("CLAUDE_CODE_USE_VERTEX") or "").strip() not in ("", "0", "false"):
            return "vertex"
        if allow_keys and (source.get("ANTHROPIC_API_KEY") or source.get("ANTHROPIC_AUTH_TOKEN")):
            return "api_key"
        return None

    # SDK credentials inherited by the daemon do not select this home's billing.
    mode = from_env(dict(os.environ), allow_keys=False)
    if mode:
        return mode
    try:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    env_block = settings.get("env") if isinstance(settings, dict) else None
    return from_env(env_block) if isinstance(env_block, dict) else None


_CLAUDE_SESSION_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_HOST_CREDS_FILE", "CLAUDE_CODE_HOST_AUTH_ENV_VAR",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
)


def probe_claude_home(
    home: Path,
    default_home: Path,
    executable: Optional[str],
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    cwd: Optional[Path] = None,
    token_reader: Optional[Callable[[Path, Path], Optional[str]]] = None,
) -> Dict[str, Any]:
    identity = claude_identity(home, default_home)
    if not any(identity.values()) and _signed_out(
            _claude_account_config(home, default_home), lambda raw: any(_claude_identity_from(raw).values())):
        identity["signedOut"] = True
    billing_mode = claude_api_billing_mode(home)
    if billing_mode:
        return _result("claude", home, status="not_configured", reason="api_billing",
                       billingMode=billing_mode, **identity)
    if not executable:
        return _result("claude", home, status="error", reason="cli_not_found", **identity)
    env = dict(os.environ)
    # A daemon started from inside a Claude Code session (an agent launching the
    # app, a terminal that exports a launcher profile) inherits variables that pin
    # which login the CLI reads, whatever CLAUDE_CONFIG_DIR says. Left in place,
    # every probed home reports that one session's account and usage.
    for key in _CLAUDE_SESSION_ENV:
        env.pop(key, None)
    if Path(home) == Path(default_home):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(home)
    options: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        # `used · resets` carries U+00B7; a cp949/cp1252 locale decode on
        # Windows mangles it and the reset time is silently dropped.
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "cwd": str(cwd) if cwd else None,
        # No console window for a background check on Windows.
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    try:
        completed = run([executable, "-p", "/usage", "--no-session-persistence"],
                        timeout=CLAUDE_USAGE_TIMEOUT_SECONDS, **options)
    except subprocess.TimeoutExpired:
        return _result("claude", home, status="error", reason="cli_timeout", **identity)
    except OSError:
        return _result("claude", home, status="error", reason="cli_failed", **identity)
    windows = parse_claude_usage(completed.stdout or "")
    details = claude_account_details(home, default_home)
    token = (token_reader or claude_access_token)(home, default_home)
    if token:
        try:
            passes = fetch_claude_passes(token)
        except Exception:
            passes = None
        if passes:
            if passes["eligible"]:
                details["resetCreditsAvailable"] = passes["available"]
                details["resetCredits"] = passes["credits"]
            if passes.get("balances"):
                details["balances"] = passes["balances"]
            if isinstance(passes.get("extraUsageEnabled"), bool):
                details["extraUsageEnabled"] = passes["extraUsageEnabled"]
    if not windows:
        reason = claude_no_limits_reason(completed.stdout or "", executable, run, options)
        return _result("claude", home, status="error", reason=reason, **identity, **details)
    return _result("claude", home, windows=windows, **identity, **details)


def _codex_window(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    used = raw.get("usedPercent")
    if not isinstance(used, (int, float)) or isinstance(used, bool):
        return None
    mins = raw.get("windowDurationMins")
    is_scoped = raw.get("limitID") not in (None, "default", "codex")
    raw_model = raw.get("model") if isinstance(raw.get("model"), str) and raw.get("model").strip() else None
    raw_name = raw.get("name") if isinstance(raw.get("name"), str) and raw.get("name").strip() else None
    model = raw_model or (raw_name if is_scoped else None)
    span = "7d" if mins == 10080 else "5h" if mins == 300 else None
    if model and span:
        label = f"{model} {span}"
    elif span:
        label = span
    else:
        label = raw_name or model or "quota"
    return {
        "id": "codex:" + str(raw.get("id") or label),
        "label": label,
        "windowDurationMins": mins if isinstance(mins, int) else None,
        "usedPercent": _clamp(used),
        "remainingPercent": 100.0 - _clamp(used),
        "resetsAt": raw.get("resetsAt") if isinstance(raw.get("resetsAt"), int) else None,
        "model": model,
        "primary": bool(raw.get("primary")) and not is_scoped,
    }


def probe_codex_home(home: Path, server_factory: Callable[[Path], Any]) -> Dict[str, Any]:
    server = server_factory(Path(home))
    try:
        server.start()
        account = server.account() or {}
        usage = server.usage() or {}
    except Exception as exc:  # the app-server raises its own error type
        reason = "unauthorized" if "401" in str(exc) or "unauthorized" in str(exc).lower() else "cli_failed"
        return _result("codex", home, status="error", reason=reason, **_codex_login(home))
    finally:
        try:
            server.close()
        except Exception:
            pass
    windows = [w for w in (_codex_window(r) for r in usage.get("windows") or [] if isinstance(r, dict)) if w]
    extra: Dict[str, Any] = {}
    reset = usage.get("resetCredits") if isinstance(usage.get("resetCredits"), dict) else None
    if reset and isinstance(reset.get("availableCount"), int):
        extra["resetCreditsAvailable"] = reset["availableCount"]
        extra["resetCredits"] = [
            {k: str(v) for k, v in item.items() if k in ("status", "resetType", "expiresAt", "grantedAt") and v is not None}
            for item in reset.get("details") or [] if isinstance(item, dict)
        ]
    credits = usage.get("credits") if isinstance(usage.get("credits"), dict) else None
    if credits:
        if credits.get("unlimited") is True:
            extra["balances"] = {"unlimitedCredits": 1.0}
        else:
            bal = _number(credits.get("balance"))
            if bal is not None and (credits.get("hasCredits") or bal > 0):
                extra["balances"] = {"creditUnits": max(0.0, bal)}
    billing = codex_billing(home)
    if billing:
        extra["billing"] = billing
    return _result(
        "codex",
        home,
        email=_email(account.get("email")),
        **_codex_login(home),
        plan=account.get("planType"),
        windows=windows,
        rateLimitReached=bool(usage.get("rateLimitReachedType")),
        status="ok" if windows else "error",
        reason=None if windows else "usage_unavailable",
        **extra,
    )


def _jwt_claims(token: str) -> Dict[str, Any]:
    import base64

    if token.count(".") < 2:
        return {}
    try:
        part = token.split(".", 2)[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def probe_token_home(provider: str, home: Path, module: Any, token_key: str) -> Dict[str, Any]:
    """Grok/Kimi: use the CLI's current access token read-only."""
    now = int(time.time())
    candidates = module._credential_candidates(Path(home))
    if not candidates:
        return _result(provider, home, status="error", reason="not_signed_in")
    live = [c for c in candidates if c.get(token_key) and (c.get("expires") is None or c["expires"] > now)]
    if not live:
        # Refreshing here would rotate the CLI's own refresh token.
        return _result(provider, home, status="error", reason="cli_login_expired")
    token = live[0][token_key]
    claims = _jwt_claims(token)
    email = _email(claims.get("email")) or _email((live[0].get("raw") or {}).get("email"))
    if provider == "grok":
        try:
            grok = fetch_grok_billing(module, token)
        except Exception:
            return _result(provider, home, status="error", reason="usage_unavailable", email=email)
        return _result(
            provider, home, email=email, plan=grok.get("plan"),
            windows=grok["windows"], balances=grok.get("balances") or {},
            status="ok" if grok["windows"] else "error",
            reason=None if grok["windows"] else "usage_unavailable",
        )
    if provider == "kimi":
        try:
            kimi = fetch_kimi_usage(module, token)
        except Exception:
            return _result(provider, home, status="error", reason="usage_unavailable", email=email)
        return _result(
            provider, home, email=kimi["email"] or email, windows=kimi["windows"],
            status="ok" if kimi["windows"] else "error",
            reason=None if kimi["windows"] else "usage_unavailable",
        )
    try:
        usage = module._live_usage(token)
    except Exception:
        return _result(provider, home, status="error", reason="usage_unavailable", email=email)
    windows = []
    for raw in usage.get("windows") or []:
        used = raw.get("usedPercent")
        if not isinstance(used, (int, float)):
            continue
        window_id = str(raw.get("id") or f"{provider}:quota")
        is_week = window_id.endswith("7d")
        windows.append({
            "id": window_id,
            "label": "7d" if is_week else "5h" if window_id.endswith("5h") else "quota",
            "windowDurationMins": 10080 if is_week else 300 if window_id.endswith("5h") else None,
            "usedPercent": _clamp(used),
            "remainingPercent": 100.0 - _clamp(used),
            "resetsAt": raw.get("resetsAt") if isinstance(raw.get("resetsAt"), int) else None,
            "model": None,
            "primary": True,
        })
    return _result(
        provider,
        home,
        email=email,
        plan=usage.get("subscriptionTier"),
        windows=windows,
        status="ok" if windows else "error",
        reason=None if windows else "usage_unavailable",
    )


def parse_antigravity_quota_summary(payload: Any, quota_payload: Any = None) -> List[Dict[str, Any]]:
    """`retrieveUserQuotaSummary` groups (+ optional `retrieveUserQuota` buckets) -> windows."""
    windows: List[Dict[str, Any]] = []
    groups = payload.get("groups") if isinstance(payload, dict) else None
    group_names: List[str] = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        name = str(group.get("displayName") or "")
        short = "Gemini" if "gemini" in name.lower() else "Claude+GPT" if ("claude" in name.lower() or "gpt" in name.lower()) else (name or "Models")
        if short not in group_names:
            group_names.append(short)
    multi_group = len(group_names) > 1
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        name = str(group.get("displayName") or "")
        short = "Gemini" if "gemini" in name.lower() else "Claude+GPT" if ("claude" in name.lower() or "gpt" in name.lower()) else (name or "Models")
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            fraction = bucket.get("remainingFraction")
            if not isinstance(fraction, (int, float)) or isinstance(fraction, bool):
                continue
            span = str(bucket.get("window") or bucket.get("bucketId") or "").lower()
            weekly = "week" in span or span.endswith("7d")
            short_window = "5h" in span or "hour" in span
            if short_window and bucket.get("disabled") is True:
                continue
            used = _clamp((1.0 - float(fraction)) * 100.0)
            reset = _iso_epoch(bucket.get("resetTime"))
            is_secondary_group = multi_group and short != "Gemini"
            windows.append({
                "id": "antigravity:" + str(bucket.get("bucketId") or f"{short}:{span}"),
                "label": f"{short} {'7d' if weekly else '5h' if short_window else span}",
                "windowDurationMins": 10080 if weekly else 300 if short_window else None,
                "usedPercent": used,
                "remainingPercent": 100.0 - used,
                "resetsAt": reset,
                "model": short if (is_secondary_group and weekly) else None,
                "primary": weekly and not is_secondary_group,
            })

    # Consumer Antigravity accounts often omit Gemini from retrieveUserQuotaSummary
    # while retrieveUserQuota exposes the active 5-hour Gemini model buckets.
    buckets = quota_payload.get("buckets") if isinstance(quota_payload, dict) else None
    if isinstance(buckets, list) and "Gemini" not in group_names:
        gemini_buckets = []
        for b in buckets:
            if not isinstance(b, dict):
                continue
            mid = str(b.get("modelId") or "").lower()
            frac = b.get("remainingFraction")
            reset = _iso_epoch(b.get("resetTime"))
            if not mid.startswith("gemini-") or reset is None:
                continue
            if not isinstance(frac, (int, float)) or isinstance(frac, bool):
                continue
            gemini_buckets.append((0 if "pro" in mid else 1, float(frac), reset, mid))
        if gemini_buckets:
            gemini_buckets.sort(key=lambda item: (item[0], item[1]))
            _, frac, reset, mid = gemini_buckets[0]
            gem_used = _clamp((1.0 - frac) * 100.0)
            has_active_5h = any(w.get("windowDurationMins") == 300 and not w.get("model") for w in windows)
            if not has_active_5h:
                windows.append({
                    "id": "antigravity:gemini-5h",
                    "label": "Gemini 5h",
                    "windowDurationMins": 300,
                    "usedPercent": gem_used,
                    "remainingPercent": 100.0 - gem_used,
                    "resetsAt": reset,
                    "model": None,
                    "primary": not any(w.get("primary") for w in windows),
                })
            if group_names:
                windows.append({
                    "id": f"antigravity:model:{mid}",
                    "label": "Gemini",
                    "windowDurationMins": 300,
                    "usedPercent": gem_used,
                    "remainingPercent": 100.0 - gem_used,
                    "resetsAt": reset,
                    "model": "Gemini",
                    "primary": False,
                })
    return windows


def _iso_epoch(value: Any) -> Optional[int]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _number(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def parse_kimi_usage(payload: Any) -> List[Dict[str, Any]]:
    """Kimi /usages: preserve actual windows; new plans have no weekly cap.

    An unscoped `usage` object is not proof of a seven-day period. Legacy
    membership names or an explicit window identify the old weekly pool.
    """
    windows: List[Dict[str, Any]] = []
    if not isinstance(payload, dict):
        return windows
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    def window(window_id: str, label: str, mins: Optional[int], detail: Any, primary: bool) -> None:
        if not isinstance(detail, dict):
            return
        limit = _number(detail.get("limit"))
        used = _number(detail.get("used"))
        remaining = _number(detail.get("remaining"))
        if used is None and limit is not None and remaining is not None:
            used = max(limit - remaining, 0.0)
        if used is None or not limit:
            return
        percent = _clamp(used * 100.0 / limit)
        windows.append({
            "id": window_id,
            "label": label,
            "windowDurationMins": mins,
            "usedPercent": percent,
            "remainingPercent": 100.0 - percent,
            "resetsAt": _iso_epoch(detail.get("resetTime") or detail.get("reset_time")),
            "model": None,
            "primary": primary,
        })

    usage = data.get("usage")
    plan = str(data.get("plan") or data.get("membership") or "").lower()
    usage_window = usage.get("window") if isinstance(usage, dict) else None
    weekly = (isinstance(usage_window, dict)
              and _number(usage_window.get("duration")) == 7
              and str(usage_window.get("timeUnit") or "").upper() in ("DAY", "DAYS", "TIME_UNIT_DAY"))
    legacy = plan in ("andante", "moderato", "allegretto", "allegro")
    window("kimi:7d" if weekly or legacy else "kimi:usage",
           "7d" if weekly or legacy else "Usage", 10080 if weekly or legacy else None, usage, True)
    for index, item in enumerate(data.get("limits") or []):
        if not isinstance(item, dict):
            continue
        spec = item.get("window") if isinstance(item.get("window"), dict) else {}
        duration = _number(spec.get("duration"))
        unit = str(spec.get("timeUnit") or "").upper()
        factor = 1 if "MINUTE" in unit else 60 if "HOUR" in unit else 1440 if "DAY" in unit else None
        mins = int(duration * factor) if duration is not None and factor else None
        label = "5h" if mins == 300 else f"{mins // 60}h" if mins and mins % 60 == 0 else "quota"
        window(f"kimi:limit:{index}", label, mins, item.get("detail"), False)
    return windows


def fetch_kimi_usage(module: Any, token: str) -> Dict[str, Any]:
    from urllib.request import Request, urlopen

    request = Request(module._USAGE_URL, headers={"Authorization": "Bearer " + token, "Accept": "application/json", "User-Agent": "kimi-code/1.0"})
    with urlopen(request, timeout=12) as response:
        payload = json.loads(response.read(1_000_000).decode("utf-8"))
    identity, _ = module._verified_email_identity(token)
    email = _email((identity.get("identity") or {}).get("email"))
    return {"windows": parse_kimi_usage(payload), "email": email}


def next_monthly_renewal(anchor: Any, now: Optional[dt.datetime] = None) -> Optional[Dict[str, Any]]:
    """Next monthly renewal from a subscription date. A date already past is
    rolled forward month by month and marked estimated: the CLI only records
    when the subscription started or was last confirmed."""
    if not isinstance(anchor, str) or not anchor:
        return None
    try:
        when = dt.datetime.fromisoformat(anchor.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    if when > now:
        return {"renewsAt": when.isoformat().replace("+00:00", "Z"), "estimated": False}
    months = 0
    candidate = when
    while candidate <= now and months < 600:
        months += 1
        year = when.year + (when.month - 1 + months) // 12
        month = (when.month - 1 + months) % 12 + 1
        day = min(when.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
        candidate = when.replace(year=year, month=month, day=day)
    return {"renewsAt": candidate.isoformat().replace("+00:00", "Z"), "estimated": True}


def codex_account_id(home: Path) -> Optional[str]:
    """The ChatGPT account id from the CLI's own auth.json (read only).

    The auth.json inventory derives the verified cross-device identity from
    this id; a probed row needs the same id or it syncs as a new account on
    every machine.
    """
    try:
        raw = json.loads((Path(home) / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _codex_account_id_from(raw)


def _codex_login(home: Path) -> Dict[str, Any]:
    account_id = codex_account_id(home)
    if account_id or not _signed_out(Path(home) / "auth.json", _codex_account_id_from):
        return {"accountID": account_id}
    return {"accountID": None, "signedOut": True}


def _codex_account_id_from(raw: Any) -> Optional[str]:
    if not isinstance(raw, dict):
        return None
    tokens = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else {}
    claims = _jwt_claims(tokens["id_token"]) if isinstance(tokens.get("id_token"), str) else {}
    auth = claims.get("https://api.openai.com/auth") if isinstance(claims.get("https://api.openai.com/auth"), dict) else {}
    for value in (tokens.get("account_id"), raw.get("account_id"), auth.get("chatgpt_account_id")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def codex_account_email(home: Path) -> Optional[str]:
    try:
        raw = json.loads((Path(home) / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tokens = raw.get("tokens") if isinstance(raw, dict) and isinstance(raw.get("tokens"), dict) else {}
    claims = _jwt_claims(tokens["id_token"]) if isinstance(tokens.get("id_token"), str) else {}
    return _email(claims.get("email")) or _email(raw.get("email") if isinstance(raw, dict) else None)


def codex_billing(home: Path, now: Optional[dt.datetime] = None) -> Optional[Dict[str, Any]]:
    """Subscription window from the CLI's own id_token claims (dates only)."""
    try:
        raw = json.loads((Path(home) / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tokens = raw.get("tokens") if isinstance(raw, dict) else None
    token = tokens.get("id_token") if isinstance(tokens, dict) else None
    claims = _jwt_claims(token) if isinstance(token, str) else {}
    auth = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    if not isinstance(auth, dict):
        return None
    return next_monthly_renewal(auth.get("chatgpt_subscription_active_until"), now)


_CLAUDE_TIERS = {"ultra": "Ultra", "max_20x": "Ultra", "max_5x": "Max", "pro": "Pro", "team": "Team", "enterprise": "Enterprise"}


def claude_account_details(home: Path, default_home: Path, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    config = _claude_account_config(home, default_home)
    try:
        raw = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    account = raw.get("oauthAccount") if isinstance(raw, dict) else None
    if not isinstance(account, dict):
        return {}
    tier_candidates = [
        str(account.get(field) or "").lower()
        for field in ("organizationRateLimitTier", "userRateLimitTier", "seatTier", "organizationType")
    ]
    plan = next(
        (label for candidate in tier_candidates for key, label in _CLAUDE_TIERS.items() if key in candidate),
        None,
    )
    details: Dict[str, Any] = {"plan": plan}
    billing = next_monthly_renewal(account.get("subscriptionCreatedAt"), now)
    if billing:
        details["billing"] = billing
    if isinstance(account.get("hasExtraUsageEnabled"), bool):
        details["extraUsageEnabled"] = account["hasExtraUsageEnabled"]
    return details


CLAUDE_PASSES_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"


def claude_keychain_service(home: Path, default_home: Path) -> str:
    """Claude Code keeps each config dir's login under its own Keychain item."""
    if Path(home) == Path(default_home):
        return "Claude Code-credentials"
    scope = hashlib.sha256(os.path.realpath(str(home)).encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{scope}"


def claude_access_token(home: Path, default_home: Path, run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """The home's current Claude Code access token, read-only; None if expired."""
    import getpass

    service = claude_keychain_service(home, default_home)
    queries = [["security", "find-generic-password", "-s", service, "-w"]]
    try:
        user = getpass.getuser()
        if user:
            queries.append(["security", "find-generic-password", "-s", service, "-a", user, "-w"])
    except Exception:
        pass
    for query in queries:
        try:
            completed = run(query, capture_output=True, text=True, timeout=5)
            if completed.returncode != 0:
                continue
            oauth = json.loads(completed.stdout).get("claudeAiOauth") or {}
        except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
            continue
        token = oauth.get("accessToken")
        expires = oauth.get("expiresAt")
        if not isinstance(token, str) or not token:
            continue
        if isinstance(expires, (int, float)) and expires / 1000 <= time.time() + 60:
            continue  # never refresh: that would rotate Claude Code's own login
        return token
    return None


def _minor_money_usd(value: Any) -> Optional[float]:
    if isinstance(value, dict) and isinstance(value.get("amount_minor"), (int, float)) and not isinstance(value.get("amount_minor"), bool):
        exponent = value.get("exponent")
        scale = 10 ** int(exponent) if isinstance(exponent, int) and 0 <= exponent <= 6 else 100
        return max(0.0, float(value["amount_minor"]) / scale)
    return _number(value)


def parse_claude_passes(payload: Any) -> Optional[Dict[str, Any]]:
    """`cedar_ember` + credit/spend status from /api/oauth/usage."""
    if not isinstance(payload, dict):
        return None
    block = payload.get("cedar_ember") if isinstance(payload.get("cedar_ember"), dict) else None
    passes = []
    if block:
        for grant in block.get("grants") or []:
            if not isinstance(grant, dict):
                continue
            left = grant.get("resets_left")
            if not isinstance(left, int):
                continue
            for _ in range(max(0, left)):
                passes.append({
                    "status": "available" if grant.get("usable_now") else "unavailable",
                    "resetType": "claudeUsageLimits",
                    "title": str(grant.get("label") or "")[:120],
                    "expiresAt": grant.get("ends_at"),
                })
    balances: Dict[str, float] = {}
    spend = payload.get("spend") if isinstance(payload.get("spend"), dict) else {}
    extra = payload.get("extra_usage") if isinstance(payload.get("extra_usage"), dict) else {}
    prepaid = _minor_money_usd(spend.get("balance"))
    if prepaid is not None:
        balances["remainingUsd"] = prepaid
    elif extra.get("is_enabled") is True and isinstance(extra.get("monthly_limit"), (int, float)):
        dec = extra.get("decimal_places")
        scale = 10 ** int(dec) if isinstance(dec, int) and 0 < dec <= 6 else 1
        used_raw = float(extra.get("used_credits") or 0.0)
        balances["remainingUsd"] = max(0.0, (float(extra["monthly_limit"]) - used_raw) / scale)
    elif spend.get("disabled_reason") == "out_of_credits" or extra.get("disabled_reason") == "out_of_credits":
        balances["remainingUsd"] = 0.0
        balances["creditsExhausted"] = 1.0
    extra_enabled = extra.get("is_enabled") if isinstance(extra.get("is_enabled"), bool) else None
    if block is None and not balances and extra_enabled is None:
        return None
    result: Dict[str, Any] = {
        "available": len(passes),
        "credits": passes,
        "atLimit": bool(block.get("at_limit")) if block else False,
        "eligible": bool(block.get("eligible")) if block else False,
    }
    if balances:
        result["balances"] = balances
    if extra_enabled is not None:
        result["extraUsageEnabled"] = extra_enabled
    return result


def fetch_claude_passes(token: str, version: str = "2.1.280") -> Optional[Dict[str, Any]]:
    from urllib.request import Request, urlopen

    # Read-only. Eligibility is per client surface, so identify as the CLI the
    # token was issued to; claiming a reset is never sent from here.
    request = Request(CLAUDE_PASSES_URL, headers={
        "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json", "User-Agent": f"claude-cli/{version} (external, cli)", "x-app": "cli",
    })
    with urlopen(request, timeout=15) as response:
        return parse_claude_passes(json.loads(response.read(2_000_000).decode("utf-8")))


def parse_grok_billing(payload: Any) -> Dict[str, Any]:
    """Grok CLI billing: the weekly credit window plus balances (no renewal date:
    billingPeriod* mirrors the weekly usage period, not the subscription)."""
    config = payload.get("config") if isinstance(payload, dict) else None
    if not isinstance(config, dict):
        return {"windows": []}
    percent = config.get("creditUsagePercent")
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    kind = str(period.get("type") or "").upper()
    weekly = "WEEK" in kind or not kind
    windows = []
    if isinstance(percent, (int, float)) and not isinstance(percent, bool):
        used = _clamp(percent)
        windows.append({
            "id": "grok:7d" if weekly else "grok:period",
            "label": "7d" if weekly else "period",
            "windowDurationMins": 10080 if weekly else None,
            "usedPercent": used,
            "remainingPercent": 100.0 - used,
            "resetsAt": _iso_epoch(period.get("end")),
            "model": None,
            "primary": True,
        })

    def val(key: str) -> Optional[float]:
        raw = config.get(key)
        return _number(raw.get("val")) if isinstance(raw, dict) else None

    prepaid_raw = val("prepaidBalance")
    cap_raw = val("onDemandCap")
    used_raw = val("onDemandUsed")
    balances: Dict[str, float] = {}
    if prepaid_raw is not None:
        balances["prepaid"] = prepaid_raw / 100.0
        if prepaid_raw > 0:
            balances["remainingUsd"] = prepaid_raw / 100.0
    if cap_raw is not None:
        balances["onDemandCap"] = cap_raw / 100.0
    if used_raw is not None:
        balances["onDemandUsed"] = used_raw / 100.0
    tier_raw = config.get("subscriptionTier")
    plan: Optional[str] = None
    if isinstance(tier_raw, str) and 1 <= len(tier_raw.strip()) <= 64:
        plan = tier_raw.strip()
    elif config.get("isUnifiedBillingUser") is True:
        plan = "Unified"
    return {
        "windows": windows,
        "balances": balances,
        "plan": plan,
    }


def fetch_grok_billing(module: Any, token: str) -> Dict[str, Any]:
    from urllib.request import Request, urlopen

    request = Request(module._BILLING_URL, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with urlopen(request, timeout=12) as response:
        return parse_grok_billing(json.loads(response.read(1_000_000).decode("utf-8")))


COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"


COPILOT_METERED_IDS = ("copilot:ai_credits", "copilot:premium_interactions")
# Quota id and the snapshot keys it is reported under, in display order.
COPILOT_COUNTERS = (
    ("copilot:ai_credits", ("ai_credits", "aiCredits")),
    ("copilot:premium_interactions", ("premium_interactions", "premiumInteractions")),
    ("copilot:chat", ("chat",)),
    ("copilot:completions", ("completions",)),
)


def copilot_counters(payload: Any) -> List[Dict[str, Any]]:
    """Every countable Copilot quota of one seat, in display order.

    The per-account and the provider-level reader both start here, so a
    provider and its account row list the same counters. An unlimited counter
    cannot run out, and a snapshot without a positive count is the placeholder
    Business and token-billing seats report.
    """
    if not isinstance(payload, dict):
        return []
    snapshots = payload.get("quota_snapshots")
    if not isinstance(snapshots, dict):
        snapshots = payload.get("quotaSnapshots")
    if not isinstance(snapshots, dict):
        return []
    counters = []
    for quota_id, keys in COPILOT_COUNTERS:
        snap = next((snapshots[key] for key in keys if isinstance(snapshots.get(key), dict)), None)
        if snap is None or snap.get("unlimited"):
            continue
        entitlement = _number(snap.get("entitlement"))
        remaining = _number(snap.get("remaining"))
        if not entitlement and not remaining:
            continue
        percent_left = _number(snap.get("percent_remaining"))
        if percent_left is None:
            percent_left = _number(snap.get("percentRemaining"))
        if percent_left is None and entitlement and remaining is not None:
            percent_left = remaining * 100.0 / entitlement
        if percent_left is None:
            continue
        counters.append({"id": quota_id, "percentRemaining": _clamp(percent_left),
                         "entitlement": entitlement, "remaining": remaining})
    return counters


def copilot_headline(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The one Copilot counter a seat is summarized by.

    The metered allowance leads when the seat reports one. A seat that reports
    only chat and completions is summarized by whichever is closest to running
    out, so it never shows as having no quota at all.
    """
    for quota_id in COPILOT_METERED_IDS:
        for row in rows:
            if row.get("id") == quota_id:
                return row
    return max(rows, key=lambda row: row.get("usedPercent") or 0.0, default=None)


def parse_copilot_user(payload: Any) -> Dict[str, Any]:
    """copilot_internal/user: premium requests and chat as monthly windows."""
    if not isinstance(payload, dict):
        return {"windows": [], "subscribed": False}
    sku = str(payload.get("access_type_sku") or "")
    reset = _iso_epoch(payload.get("quota_reset_date_utc") or payload.get("quota_reset_date"))
    labels = {"copilot:ai_credits": "AI credits", "copilot:premium_interactions": "Premium",
              "copilot:chat": "Chat", "copilot:completions": "Completions"}
    windows = []
    for counter in copilot_counters(payload):
        windows.append({
            "id": counter["id"], "label": labels[counter["id"]], "windowDurationMins": None,
            "usedPercent": 100.0 - counter["percentRemaining"], "remainingPercent": counter["percentRemaining"],
            "resetsAt": reset, "model": None, "primary": False,
            "remainingCount": counter["remaining"], "entitlement": counter["entitlement"],
        })
    headline = copilot_headline(windows)
    if headline is not None:
        headline["primary"] = True
    return {
        "windows": windows,
        "subscribed": bool(windows) or (sku not in ("", "no_access")),
        "plan": payload.get("copilot_plan") if sku not in ("", "no_access") else None,
        "login": payload.get("login") if isinstance(payload.get("login"), str) else None,
        "canSignupFree": bool(payload.get("can_signup_for_limited")),
    }


def gh_accounts(run: Callable[..., Any] = subprocess.run) -> List[Dict[str, str]]:
    """Every github.com account the gh CLI is logged into: (login, token).

    A `gh` that did not answer in time raises: that is not a signed-out CLI."""
    try:
        status = run(["gh", "auth", "status", "--hostname", "github.com", "--json", "hosts"],
                     capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        hosts = json.loads(status.stdout).get("hosts", {}).get("github.com", []) if status.returncode == 0 else []
    except (OSError, ValueError, AttributeError):
        hosts = []
    logins = [h.get("login") for h in hosts if isinstance(h, dict) and isinstance(h.get("login"), str)]
    accounts = []
    for login in logins or [None]:
        args = ["gh", "auth", "token", "--hostname", "github.com"] + (["--user", login] if login else [])
        try:
            out = run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        except OSError:
            continue
        token = (out.stdout or "").strip()
        if out.returncode == 0 and token:
            accounts.append({"login": login or "", "token": token})
    return accounts


def _money(value: Any) -> Optional[float]:
    try:
        amount = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return amount if amount >= 0 and amount == amount and amount != float("inf") else None


def parse_auggie_status(raw: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """`auggie account status --json`: credits left in the billing cycle."""
    if not isinstance(raw, dict):
        return {"status": "error", "reason": "usage_unavailable"}
    remaining = _money(raw.get("amountRemaining"))
    included = _money(raw.get("amountIncludedPerCycle"))
    ends = raw.get("billingCycleEndDate")
    ends_at = None
    if isinstance(ends, str):
        try:
            ends_at = int(dt.datetime.fromisoformat(ends.replace("Z", "+00:00")).timestamp())
        except ValueError:
            ends_at = None
    fields: Dict[str, Any] = {"plan": raw.get("planName") if isinstance(raw.get("planName"), str) else None}
    if remaining is not None:
        fields["balances"] = {"remainingUsd": remaining, **({"includedUsd": included} if included is not None else {})}
    if ends_at:
        fields["billing"] = {"renewsAt": dt.datetime.fromtimestamp(ends_at, dt.timezone.utc).isoformat().replace("+00:00", "Z"), "estimated": False}
    if not included:
        # A plan without included credits has no meter to draw.
        return {**fields, "status": "error", "reason": "not_subscribed"}
    left = max(0.0, min(100.0, (remaining or 0.0) / included * 100))
    fields["windows"] = [{
        "id": "auggie:credits", "label": "credits", "windowDurationMins": None,
        "usedPercent": round(100 - left, 1), "remainingPercent": round(left, 1),
        "resetsAt": ends_at, "model": None, "primary": True,
    }]
    return {**fields, "status": "ok", "reason": None}


def probe_auggie(executable: str, run: Callable[..., Any] = subprocess.run) -> Dict[str, Any]:
    home = HOME / ".augment"
    try:
        proc = run([executable, "account", "status", "--json"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        raw = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        raw = None
    if raw is None:
        return _result("auggie", home, status="error", reason="cli_failed")
    return _result("auggie", home, **parse_auggie_status(raw))


_AMP_SIGNED_IN = re.compile(r"Signed in as\s+(\S+)")
_AMP_CREDITS = re.compile(r"credits:\**\s*\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+remaining", re.IGNORECASE)


def parse_amp_usage(text: str) -> Dict[str, Any]:
    """`amp usage`: signed-in account and the credit balance (no included amount)."""
    signed_in = _AMP_SIGNED_IN.search(text or "")
    credits = _AMP_CREDITS.search(text or "")
    if not credits:
        return {"status": "error", "reason": "usage_unavailable", "email": _email(signed_in.group(1)) if signed_in else None}
    return {"status": "ok", "reason": None, "email": _email(signed_in.group(1)) if signed_in else None,
            "balances": {"remainingUsd": _money(credits.group(1)) or 0.0}}


def probe_amp(executable: str, run: Callable[..., Any] = subprocess.run) -> Dict[str, Any]:
    home = HOME / ".amp"
    try:
        proc = run([executable, "usage"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        text = proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return _result("amp", home, status="error", reason="cli_failed")
    return _result("amp", home, **parse_amp_usage(text))


def probe_copilot(run: Callable[..., Any] = subprocess.run) -> List[Dict[str, Any]]:
    from urllib.request import Request, urlopen

    rows = []
    for account in gh_accounts(run):
        home = Path("gh") / (account["login"] or "default")
        try:
            request = Request(COPILOT_USER_URL, headers={
                "Authorization": "token " + account["token"], "Accept": "application/json",
                "Editor-Version": "vscode/1.99.0", "User-Agent": "AgentCat",
            })
            with urlopen(request, timeout=15) as response:
                parsed = parse_copilot_user(json.loads(response.read(1_000_000).decode("utf-8")))
        except Exception:
            rows.append(_result("copilot", home, status="error", reason="usage_unavailable"))
            continue
        if not parsed["subscribed"]:
            rows.append(_result("copilot", home, status="error", reason="not_subscribed", accountID=parsed["login"]))
            continue
        rows.append(_result("copilot", home, windows=parsed["windows"], plan=parsed["plan"], accountID=parsed["login"],
                            status="ok" if parsed["windows"] else "error",
                            reason=None if parsed["windows"] else "usage_unavailable"))
    return rows


CURSOR_PLAN_INFO_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetPlanInfo"
CURSOR_PERIOD_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
CURSOR_USAGE_SUMMARY_URL = "https://cursor.com/api/usage-summary"


def cursor_access_token(run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """Read Cursor CLI's Keychain access token read-only; never touch cursor-refresh-token (R1)."""
    try:
        completed = run(
            ["/usr/bin/security", "find-generic-password", "-s", "cursor-access-token", "-w"],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
        )
        token = (completed.stdout or "").strip() if completed.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, AttributeError):
        return None
    if not token:
        return None
    claims = _jwt_claims(token)
    exp = _number(claims.get("exp"))
    if exp is not None and exp <= time.time() + 60:
        return None
    return token


def _ms_epoch(value: Any) -> Optional[int]:
    num = _number(value)
    if num is not None and num > 1_000_000_000_000:
        return int(num // 1000)
    if num is not None and num > 1_000_000_000:
        return int(num)
    if isinstance(value, str):
        return _iso_epoch(value)
    return None


def parse_cursor_usage(
    plan_payload: Any,
    usage_payload: Any,
    summary_payload: Any = None,
    fallback_plan: Optional[str] = None,
) -> Dict[str, Any]:
    plan_info = plan_payload.get("planInfo") if isinstance(plan_payload, dict) and isinstance(plan_payload.get("planInfo"), dict) else {}
    plan_name = plan_info.get("planName") if isinstance(plan_info.get("planName"), str) and plan_info.get("planName").strip() else fallback_plan
    period_kind = str(plan_info.get("includedUsagePeriod") or "").upper()
    is_weekly = "WEEK" in period_kind
    reset_at = _ms_epoch(plan_info.get("includedUsageResetsAt")) or _ms_epoch(
        usage_payload.get("billingCycleEnd") if isinstance(usage_payload, dict) else None
    )
    renews_epoch = _ms_epoch(plan_info.get("billingCycleEnd"))
    billing = (
        {"renewsAt": dt.datetime.fromtimestamp(renews_epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z"), "estimated": False}
        if renews_epoch else None
    )

    plan_usage = usage_payload.get("planUsage") if isinstance(usage_payload, dict) and isinstance(usage_payload.get("planUsage"), dict) else {}
    total_used = _number(plan_usage.get("totalPercentUsed"))
    auto_used = _number(plan_usage.get("autoPercentUsed"))
    api_used = _number(plan_usage.get("apiPercentUsed"))

    windows: List[Dict[str, Any]] = []
    if total_used is not None:
        clamped = _clamp(total_used)
        windows.append({
            "id": "cursor:7d" if is_weekly else "cursor:period",
            "label": "7d" if is_weekly else "30d",
            "windowDurationMins": 10080 if is_weekly else None,
            "usedPercent": clamped,
            "remainingPercent": 100.0 - clamped,
            "resetsAt": reset_at,
            "model": None,
            "primary": True,
        })
        for model_label, val in (("API", api_used), ("Auto", auto_used)):
            if val is not None and abs(val - total_used) >= 0.5:
                m_used = _clamp(val)
                windows.append({
                    "id": f"cursor:{model_label.lower()}",
                    "label": model_label,
                    "windowDurationMins": 10080 if is_weekly else None,
                    "usedPercent": m_used,
                    "remainingPercent": 100.0 - m_used,
                    "resetsAt": reset_at,
                    "model": model_label,
                    "primary": False,
                })

    balances: Dict[str, float] = {}
    if isinstance(summary_payload, dict):
        indiv = summary_payload.get("individualUsage") if isinstance(summary_payload.get("individualUsage"), dict) else {}
        ondemand = indiv.get("onDemand") if isinstance(indiv.get("onDemand"), dict) else {}
        if ondemand.get("enabled") is True:
            rem_cents = _number(ondemand.get("remaining"))
            if rem_cents is not None and rem_cents >= 0:
                balances["remainingUsd"] = rem_cents / 100.0

    result: Dict[str, Any] = {
        "plan": plan_name,
        "windows": windows,
        "status": "ok" if windows else "error",
        "reason": None if windows else ("not_subscribed" if str(plan_name or "").lower() == "free" else "usage_unavailable"),
    }
    if billing:
        result["billing"] = billing
    if balances:
        result["balances"] = balances
    return result


def fetch_cursor_usage(token: str) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    from urllib.request import Request, urlopen

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}
    plan_req = Request(CURSOR_PLAN_INFO_URL, data=b"{}", headers=headers, method="POST")
    with urlopen(plan_req, timeout=10) as resp:
        plan_payload = json.loads(resp.read(500_000).decode("utf-8"))
    usage_req = Request(CURSOR_PERIOD_USAGE_URL, data=b"{}", headers=headers, method="POST")
    with urlopen(usage_req, timeout=10) as resp:
        usage_payload = json.loads(resp.read(500_000).decode("utf-8"))
    summary_payload: Optional[Dict[str, Any]] = None
    try:
        claims = _jwt_claims(token)
        sub = str(claims.get("sub") or "").split("|")[-1]
        if sub:
            sum_headers = {"Accept": "application/json", "Cookie": f"WorkosCursorSessionToken={sub}%3A%3A{token}"}
            sum_req = Request(CURSOR_USAGE_SUMMARY_URL, headers=sum_headers, method="GET")
            with urlopen(sum_req, timeout=6) as resp:
                summary_payload = json.loads(resp.read(500_000).decode("utf-8"))
    except Exception:
        summary_payload = None
    return plan_payload, usage_payload, summary_payload


def probe_cursor(
    executable: Optional[str],
    home: Optional[Path] = None,
    run: Callable[..., Any] = subprocess.run,
    token_reader: Optional[Callable[[], Optional[str]]] = None,
    fetcher: Callable[[str], Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]] = fetch_cursor_usage,
) -> Dict[str, Any]:
    cursor_home = Path(home) if home is not None else (HOME / ".cursor")
    email: Optional[str] = None
    plan_fallback: Optional[str] = None
    cfg_path = cursor_home / "cli-config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        auth_info = cfg.get("authInfo") if isinstance(cfg, dict) and isinstance(cfg.get("authInfo"), dict) else {}
        email = _email(auth_info.get("email"))
    except (OSError, ValueError):
        pass

    if executable:
        try:
            env = {**os.environ, "NO_OPEN_BROWSER": "1"}
            proc = run(
                [executable, "about", "--format", "json"],
                capture_output=True, text=True, timeout=8, stdin=subprocess.DEVNULL, env=env,
            )
            if proc.returncode == 0:
                about = json.loads(proc.stdout)
                if isinstance(about, dict):
                    email = _email(about.get("userEmail")) or email
                    tier = about.get("subscriptionTier")
                    if isinstance(tier, str) and tier.strip():
                        plan_fallback = tier.strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    token = token_reader() if token_reader is not None else cursor_access_token(run)
    if not token:
        if not email and not cfg_path.is_file():
            return _result("cursor", cursor_home, status="error", reason="not_signed_in")
        return _result("cursor", cursor_home, status="error", reason="cli_login_expired", email=email, plan=plan_fallback)

    try:
        plan_payload, usage_payload, summary_payload = fetcher(token)
    except Exception:
        return _result("cursor", cursor_home, status="error", reason="usage_unavailable", email=email, plan=plan_fallback)

    parsed = parse_cursor_usage(plan_payload, usage_payload, summary_payload, fallback_plan=plan_fallback)
    return _result("cursor", cursor_home, email=email, **parsed)
