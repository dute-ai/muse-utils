# budgetor

Budget governance for flat-rate coding-agent plans (Claude Max, ChatGPT
Pro). On a flat-rate plan the scarce resource is shared, regenerating
**quota**, not dollars — and one runaway agent run can burn the whole
pool. Budgetor meters that quota passively, organizes agents into
durable per-project teams with fixed model/effort assignments, and
gates launches against the remaining budget.

Budgetor is a deterministic service, not an agent: agents request,
policy decides, only the human approves exceptions.

Design: [budgetor-spec.md](budgetor-spec.md) — the lease protocol and
signal ladder.

## Components

- `agent_meter.py` — read-only token meter for Claude Code and Codex
  session transcripts. Per-model and per-session splits, effort levels,
  and the server-reported Codex quota state. Transcript metering is the
  ground truth; nothing here trusts an agent's self-report.
- `budgetor_mcp.py` — MCP server exposing `budget_status`,
  `budget_check`, and `budget_team`, so agents can check in and ask
  before a long run. Advisory verdicts: OK / WARN / DEGRADE / STOP,
  plus team gates (NO_TEAM / MISMATCH / UNKNOWN_MEMBER).
- `teams.py` — durable per-project team registry (human-editable
  YAML). A member is a durable identity for a project — role, pool,
  fixed model and effort, sub-account — not an ephemeral subagent.
  Effort is fixed at team formation because changing it mid-session
  invalidates the prompt cache on both providers.
- `launcher.py` — starts a member session with its model and effort
  set at launch, after a pre-flight `budget_check` gate. Headless,
  tmux, and Terminal.app-spawned modes (macOS keychain credentials are
  only reachable from processes inside the GUI login session).
- `budgetor_hook.py` — Claude Code PreToolUse hook: hard enforcement.
  Blocks a tool call (exit 2, reason on stderr) only when a team
  member's per-member token cap (`cap_5h` / `cap_7d` in the registry)
  is exceeded, with burn attributed from the transcripts. Fail-open by
  design, and observe-only until a cap is set. Claude Code only —
  Codex has no equivalent hook surface. Registration in
  `settings.json` is a separate, human-chosen step.

## Status

Prototype, built and verified live on macOS (Dec 2026): metering, the
MCP check-in tools, the team registry, and Claude-pool launches work
end to end. Hard enforcement (tool-call hooks) and the lease ledger
are designed but not yet built.
