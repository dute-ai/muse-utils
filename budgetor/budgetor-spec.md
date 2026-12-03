# Budgetor — lease protocol and signal ladder

**Status:** draft spec, Dec 2026. Built from measured usage, not from first principles.
**Problem it solves:** on flat-rate plans (Claude Max $100/mo, ChatGPT Pro $200/mo) the
budget is not dollars but a shared, regenerating quota. The agent and the human draw
from the same pool, the agent cannot see its own burn, and one runaway run can take
the human's access for hours. A plan burned out by a single run is the symptom.

## Evidence (agent-meter, one week of measured usage)

- A handful of multi-day mega-sessions dominate the week's burn; the long
  tail of ordinary sessions is nearly noise by comparison.
- Burn is **cache reads**, not output: the largest session's output tokens
  were a rounding error against its total. The cost driver is a huge
  context re-read turn after turn.
- The mega-runs ran at **xhigh** effort, with reasoning/thinking tokens to
  match.
- Codex quota is **server-reported**: a single weekly window, `used_percent` +
  `resets_at`, stamped into every session file. The window hit **100% twice
  in one week**. The raw-token total that exhausted it is a
  pattern-specific calibration, not a constant: the same window on fresh
  (uncached) input exhausts far sooner.
- Claude quota is **opaque by design**: Anthropic publishes multipliers only
  (Max = 5x Pro per 5-hour session and weekly; Fable ≤ 50% of weekly; Ultra =
  10x weekly, no 5-hour cap for verified accounts). Nothing in the transcripts.
  Live % only in Settings > Usage.

## Design principles

1. **The Budgetor is a deterministic service, not an agent.** Accounting and
   authorization are not LLM-mediated. A worker agent that can argue with its
   budgetor will — "this task is critical, I need an exception" is a
   social-engineering attack on the quota. The Budgetor is the bank, not a peer.
   LLM involvement is limited to forecasting burn from a task description and
   post-hoc analysis — never accounting, never authorization.
2. **Passive metering is ground truth.** Token counts come from the transcripts
   on the Mac, not from agents' self-reports. Agents do not know their own
   token counts, and a runaway agent's self-report is worthless.
3. **Policy is set by the human, once.** Agents request; policy decides; only
   the human approves exceptions.
4. **Per-agent sub-accounts.** Each agent identity gets its own budget, so one
   rogue run cannot starve the others (noisy-neighbor problem). The identity
   is a durable team member (see Team formation), not an ephemeral session.
5. **A reserve floor for the human.** The quota the agents may touch is what
   remains after the human's headroom (e.g. never let agents take the Claude
   5-hour window below 30%).

## Architecture — four parts, one daemon on the Mac

| Part | What it is | Status |
|---|---|---|
| Sensors | `agent-meter` parses Claude Code + Codex transcripts: per-session / per-project / per-model / per-window tokens, effort, thinking tokens, Codex quota % | Built, running |
| Ledger | Per-agent, per-project accounts against each pool (Claude 5h + weekly; Codex weekly). Estimate vs. actual reconciled at settle. | To build |
| Policy | Caps, reserve floors, reset-aware scheduling, exception rules. Human-owned. | To build |
| Actuators | MCP server (cooperative path) + hooks (hard path). tmux control (kill/pause a pane) is fallback only — the human uses the Claude/Codex apps more than tmux now, so enforcement must work in-app, not assume a pane exists | MCP built; hooks to build |

## Team formation — step 0, before any lease

A project gets a **durable team**, created once and revised deliberately —
not spawned per task. This is not a subagent: a subagent is an ephemeral
child spun up inside one session for one subtask and discarded. A team
member persists across sessions for the life of the project (e.g.
a long-lived tooling project), and carries identity, history, and a
track record.

Each member is a registry entry:

- **Identity + role** — e.g. architect, implementer, reviewer, tester.
- **Pool + model + effort, fixed at formation** — this is where model/effort
  are picked. Fixing them per member, per session, is what makes the cache
  finding workable: no mid-run effort/model switches (which invalidate the
  prompt cache), changes happen only between sessions, at re-formation.
- **Sub-account** — the member's own budget line in the ledger; leases are
  granted to a member, never to an anonymous session. Estimate-vs-actual
  history accrues to the member, so grant sizing learns who estimates well.
- **Context scope** — what project memory/state the member carries across
  its sessions (the self-improvement surface: a durable member is the unit
  that can actually get smarter across sessions; an ephemeral subagent
  cannot).

Formation is a human-approved step: propose the roster (roles × pool ×
model × effort, sized from meter data for that project), the human approves
or edits it, Budgetor writes the registry. Re-formation — swapping a member's
model, raising its effort, adding a member — is likewise explicit, and
takes effect on that member's next session, never mid-session.

**Existing projects prompt for formation.** When Budgetor encounters a
project with real activity but no team in the registry — detected on a
meter run, a `budget_status` / `budget_check` call, or (once hooks land)
a new session starting in that project — it prompts the human to form one.
The prompt is a pre-filled proposal, not a blank question: a draft roster
inferred from that project's measured usage (models and efforts actually
in use, session mix), for him to approve / edit / dismiss. Rules:

- Never auto-form: no registry entry without his approval.
- Prompt once per project; the prompt/dismissal is recorded so it does
  not nag on every session. Re-prompting is manual.
- Until a team exists, metering and advisory continue as today, but no
  lease can be granted for that project — there is no member identity or
  sub-account to grant against. `budget_check` says so explicitly
  (`NO_TEAM`) instead of silently treating the session as anonymous.
- The first case this fired on: a heavy project with sustained daily
  activity and no team formed yet.

**Global check-in (installed Dec 2026).** Sessions learn about teams
from one global instruction, not per-project files: a "Budgetor team
check-in" section in `~/.claude/CLAUDE.md` (appended) and
`~/.codex/AGENTS.md` (created). It tells every new session to call
`budget_team` for its project at start, identify as the member matching
its own pool/model/effort, pass `project` + `member` to `budget_check`
before long runs, surface NO_TEAM drafts to the human without ever
forming a team itself, and stay silent on under-threshold projects.
Per-project instruction files are only for roster overrides. The first
team was formed from the first draft (lead astra@high, implementer
Opus@medium, reviewer Fable@medium, tester auto-review@low).

## Lease protocol

Reporting alone is a dashboard. The interaction that changes behavior is a lease:

1. **Request** — before a big run, a team member declares: task and
   estimated tokens. Model/effort are not declared per run — they come from
   the member's registry entry. (`budget.request`)
2. **Grant** — the Budgetor returns a lease: max tokens, max wall-clock,
   model/effort ceiling, expiry. Granted against the ledger, after the reserve
   floor. A grant can be partial: "2B tokens on astra at high, not xhigh."
3. **Heartbeat** — the Budgetor meters actual burn against the lease from the
   transcripts. The agent may also poll (`budget.status`).
4. **Signal** — OK / WARN / DEGRADE / STOP (see ladder). Delivered via MCP
   tool responses and, for enforcement, via hooks that do not depend on the
   agent's cooperation.
5. **Settle** — run ends; actuals reconcile into the ledger. Estimate-vs-actual
   feeds the next grant. An agent whose estimates are consistently fiction gets
   smaller grants — this is also where the self-improvement loop plugs in.

## Signal ladder (in order of escalation)

Ordered by what the measured burn says matters — context re-reads first:

1. **Compact now** — summarize and restart the session instead of carrying a
   multi-day context. Attacks the dominant burn driver directly.
2. **Effort down** — xhigh → medium. The mega-runs were xhigh. Caveat:
   changing effort mid-session the normal way (top-level
   `reasoning.effort` / `output_config.effort`, or `/effort` in Claude Code)
   is rendered into the prompt / counts as a prefix change — it invalidates
   the prompt cache and, on GPT-6.2, drops prior reasoning items. The
   cache-preserving routes (OpenAI appended `configuration_update`, Claude
   per-message effort, beta) are not what the harnesses expose. So effort
   down is not a free mid-run rung: apply it at lease grant (pick effort per
   run) or bundle it with compact/restart, where the recompute is already
   being paid.
3. **Model down** — Opus → Sonnet, astra → its mini sibling.
4. **Defer** — queue the heavy job until after the reset (the Codex window
   has a known weekly reset; a quota-aware scheduler just waits).
5. **Failover** — route the task to the other pool: Claude work moves to Codex
   when the Claude window is thin. Two plans become one managed portfolio.
6. **STOP** — checkpoint state, block further tool calls via the hook, resume
   after reset. tmux pane-kill only where a pane actually exists (fallback);
   app sessions have no pane to kill, so the hook denial is the stop. A cap
   hit is a pause with resumable state, not total loss.

## Quota asymmetry — the hard part

- **Codex is observable:** `used_percent` and reset time arrive with the
  transcripts. The Budgetor can read exact quota. No guessing.
- **Claude is inferable:** no absolute numbers, no transcript fields. The
  Budgetor must model the window from measured burn plus observed limit hits,
  and calibrate the model each time a hit occurs. The live % from Settings >
  Usage is the only ground truth, and it is manual.
- This asymmetry is a product fact, not a bug to fix: any cross-vendor budget
  governor reads one pool and models the other.

## Build order

1. Meter (done) — `~/agent-meter/agent_meter.py`
2. Ledger + MCP status tool — agents can ask "how much do I have left?" (done)
3. Team registry (done) — `teams.py` + `~/agent-meter/teams.yaml`:
   durable per-project roster, model + effort fixed at formation, declare +
   verify identity binding, NO_TEAM prompt (once, recorded) above
   >10 sessions or >100M tokens / 7d, draft roster from measured usage.
   Exposed via MCP `budget_team` and the `budget_check` team gate.
4. Member launcher (built) — `launcher.py`: pre-flight budget_check
   gate (STOP/NO_TEAM/MISMATCH refuses), then a top-level session with the
   member's model + effort set at launch; `headless` (one task, to
   completion) or `tmux` (interactive) mode; every launch logged to
   `~/agent-meter/launches.jsonl`, Claude via a launcher-generated
   `--session-id` (exact binding), Codex via post-hoc rollout match.
   Verified end-to-end for the Claude pool (implementer + reviewer
   completed check-in tasks, transcripts bound to launcher session-ids),
   after two environment findings: (a) Claude launches must spawn inside
   the GUI login session — credentials live in the macOS login keychain,
   which SSH-spawned processes (including SSH-spawned tmux) cannot reach,
   so OAuth refresh fails with "session expired" even after a fresh
   /login. Launcher mode `terminal` solves it: it writes a spec + runner
   script and has Terminal.app execute the headless launch. (b) Codex
   pool: the CLI starts fine and runs entitled models (gpt-5.6-luna
   verified), but gpt-6.2-* is denied to the standalone-CLI channel
   server-side (`model_not_in_accessible_catalog`) — every successful
   astra session originated from Codex Desktop (embedded alpha engine).
   Updating the CLI did not change this; it is an
   entitlement-by-client difference. The app-server route was tested
   and is closed: the Desktop app's server listens on stdio only
   (no attachable endpoint), and the standalone package's remote-control
   daemon (`codex exec --remote`) rejects local exec connections
   (401; pairing is for external remote-control clients) — and being the
   release-channel binary, it would carry the CLI's entitlement anyway.
   Codex members therefore remain app-started + self-check-in until
   the provider entitles the CLI channel to the newer models. App (GUI)
   sessions remain unlaunchable externally by design.
5. Hooks (built Dec 2026) — `budgetor_hook.py`: Claude Code PreToolUse
   hook, stdlib-only, fail-open (any error allows). Blocks (exit 2 + reason
   on stderr, the mechanism subagent-budget ships) only when a member's
   per-member token cap (`cap_5h` / `cap_7d` in teams.yaml) is exceeded,
   with burn attributed from the transcripts by project + pool + model;
   member identity is read from the session transcript's own
   budget_check declaration. No cap set = observe-only. Mismatch is
   warn-only in v1. Codex has no PreToolUse hook surface, so its
   enforcement stays the launcher gate + app self-check-in. Registration
   in settings.json is a separate, human-chosen step.
6. Lease grant/settle — full protocol, granted to team members
7. Scheduler — reset-aware deferral and cross-pool failover

## Open questions

- Claude calibration: what is 5x Pro in tokens for a given model mix? Only a
  limit hit (or the Settings > Usage readout) calibrates it.
- Where leases live: SQLite on the Mac, next to the transcripts.
- Exception UX: agent requests an extension → human approves on a card,
  same pattern as other approvals (~30 min window).
- Should the Budgetor also govern the $100/$200 API credits that come with
  Max/Ultra? Separate pool, same ledger shape.
