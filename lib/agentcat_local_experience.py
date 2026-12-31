"""Local-only hook observations. Counts never include prompts or identifiers."""
import datetime as dt
from typing import Any, Optional


def stamp(value: float) -> str:
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat().replace("+00:00", "Z")


# Tool hooks run in the background, where Claude Code does not enforce their timeout.
# On a busy machine one can start a few seconds after the event it reports.
TOOL_HOOK_GRACE_SECONDS = 5


def session_observation(event: str, payload: Any, session_key: str, now: int,
                        started_at: Optional[float] = None,
                        call: Optional[str] = None) -> Optional[dict]:
    if not session_key or not isinstance(payload, dict):
        return None
    state = {"SessionStart": "running", "UserPromptSubmit": "running", "PostToolUse": "running",
             "PostToolUseFailure": "running",
             "Stop": "completed", "SessionEnd": "completed", "PermissionRequest": "waiting"}.get(event)
    if event == "Notification" and payload.get("notification_type") in ("permission_prompt", "idle_prompt"):
        state = "waiting"
    if not state:
        return None
    observation = {"session": session_key, "state": state, "observedAt": now}
    if started_at is not None:
        observation["startedAt"] = started_at
    if event in ("PostToolUse", "PostToolUseFailure"):
        observation["tool"] = True
    if call and (observation.get("tool") or event == "PermissionRequest"):
        observation["call"] = call
    return observation


def _order(observation: dict) -> float:
    started, observed = observation.get("startedAt"), observation["observedAt"]
    # observedAt is whole seconds and taken later; a start beyond it means the
    # clock moved back in between.
    return started if type(started) in (int, float) and started < observed + 1 else observed


def _is_late_tool_hook(observation: dict, previous: Optional[dict]) -> bool:
    """True when a slow background hook reports a call from before `previous`."""
    if not observation.get("tool") or not previous:
        return False
    if _order(observation) - _order(previous) > TOOL_HOOK_GRACE_SECONDS:
        return False
    if previous.get("state") == "completed":
        return True
    # Only the call that asked for permission can answer the request.
    return (previous.get("state") == "waiting" and bool(previous.get("call"))
            and observation.get("call") != previous["call"])


def session_summary(observations: list, now: int) -> dict:
    valid = [x for x in observations
             if isinstance(x.get("session"), str) and type(x.get("observedAt")) is int
             and 0 <= now - x["observedAt"] <= 600]
    latest = {}
    for observation in sorted(valid, key=_order):
        previous = latest.get(observation["session"])
        if _is_late_tool_hook(observation, previous):
            continue
        if (observation.get("state") == "waiting" and "call" not in observation
                and previous and previous.get("state") == "waiting" and previous.get("call")):
            # The reminder notification does not name the call it is about.
            observation = {**observation, "call": previous["call"]}
        latest[observation["session"]] = observation
    counts = {"waiting": 0, "running": 0, "completed": 0}
    for row in latest.values():
        if row.get("state") in counts:
            counts[row["state"]] += 1
    return {**counts, "provider": "claude", "updatedAt": stamp(now),
            "expiresAt": stamp(min((x["observedAt"] + 600 for x in latest.values()), default=now)),
            "source": "claude-hooks"}
