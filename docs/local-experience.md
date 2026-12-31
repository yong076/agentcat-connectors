# Optional local session observations

The snapshot includes `localExperience.sessions` and the two-second activity
response includes `attentionSessions`. These are observations only: no quota
claim, account action, approval reply or provider request occurs.

Claude hooks: SessionStart, UserPromptSubmit, PostToolUse and PostToolUseFailure report running;
PermissionRequest and permission/idle notifications report attention needed;
Stop and SessionEnd clear it. The two tool hooks are installed with `"async": true`, so Claude Code
never waits for them; events are ordered by when each hook started. The event store uses installation-scoped opaque
session identities. The new observation hooks persist only collector-owned state, dropping tool
arguments/results and other incoming fields before storage. The public projection
carries counts only. Missing follow-up
observations expire after ten minutes. An idle prompt is not necessarily a
permission request.

Run the sandboxed unittest suite, including `test_local_experience`. Installing
new hooks is a separate connector update step; tests do not modify live CLI
settings. Older clients ignore the additive fields. Non-interactive CLI modes
still need separate real-service evidence.

External gateway discovery and display were removed after the owner clarified
that the intended exploration is an Agent Cat-owned gateway. See the separate
fixture-only gateway lab; it is not installed, started or imported by agentcatd.
