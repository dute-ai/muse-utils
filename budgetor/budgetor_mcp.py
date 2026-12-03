#!/usr/bin/env python3
"""budgetor_mcp: MCP server exposing Budgetor status + pre-run checks.

Steps 2-3 of the Budgetor build order (see budgetor-spec.md): agents can
ask "how much do I have left?" before and during a run, and Budgetor knows
the durable per-project teams (teams.py registry): budget_check accepts a
project + member, verifies the declared member against the registry
(declare + verify), and returns NO_TEAM for a heavy project with no team
formed yet, surfacing the formation prompt once. Still advisory: no
leases, no enforcement (hooks and leases are later steps).

Transport: stdio, newline-delimited JSON-RPC (MCP 2024-11-05), stdlib only.
Metering is imported from agent_meter.py in the same directory and cached
in-process for CACHE_TTL seconds, since a full transcript scan takes ~5s.
Quota facts:
- Codex quota is server-reported (used_percent + reset) in the transcripts.
- Claude quota is not published in absolute tokens; this tool reports burn
  in the current 5h / weekly windows and labels the quota as uncalibrated.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_meter as am
import teams as tm

CACHE_TTL = 120
_cache = {"ts": 0, "data": None}

# Pattern-specific calibration from the Nov 30, 2026 incident: the 7 days
# before the Codex weekly window hit 100% burned ~4.11B raw tokens. Cached
# input dominates that figure, so treat it as this fleet's yardstick only.
CODEX_WEEKLY_RAW_TOKENS_AT_100 = 4_110_000_000


def load_data():
    now = time.time()
    if _cache["data"] and now - _cache["ts"] < CACHE_TTL:
        return _cache["data"]
    sessions = am.claude_sessions() + am.codex_sessions()
    nowdt = datetime.now(timezone.utc)
    data = dict(
        sessions=sessions,
        now=nowdt,
        w5=am.window_tokens(sessions, nowdt - timedelta(hours=5), nowdt),
        w24=am.window_tokens(sessions, nowdt - timedelta(hours=24), nowdt),
        w7d=am.window_tokens(sessions, nowdt - timedelta(days=7), nowdt),
        rl=dict(am.LATEST_RL),
    )
    _cache.update(ts=now, data=data)
    return data


def fmt(n):
    return am.fmt(int(n))


def by_model_lines(w, source):
    items = [(m, n) for (s, m), n in w.items() if s == source and n]
    items.sort(key=lambda kv: -kv[1])
    return ", ".join(f"{m} {fmt(n)}" for m, n in items) or "no burn"


def codex_quota(rl):
    if not rl.get("rl"):
        return None
    r = rl["rl"]
    pr = r.get("primary") or {}
    reset = pr.get("resets_at")
    reset_s = (datetime.fromtimestamp(reset).astimezone().strftime("%a %b %d %H:%M %Z")
               if reset else "unknown")
    return dict(plan=r.get("plan_type"), used_percent=pr.get("used_percent", 0),
                resets_at=reset_s,
                reported_at=rl["ts"].astimezone().strftime("%b %d %H:%M") if rl.get("ts") else "?")


def team_lines(d, record=True):
    """Team state for the heaviest projects: formed rosters, and the
    one-time NO_TEAM formation prompt for heavy unformed projects."""
    reg = tm.load_registry()
    projects = {}
    for s in d["sessions"]:
        projects.setdefault(s["cwd"], []).append(s)
    ranked = sorted(projects, key=lambda p: -sum(s["total"] for s in projects[p]))
    lines = []
    for proj in ranked[:3]:
        stats = tm.project_stats(d["sessions"], proj)
        team = tm.get_team(reg, proj)
        if team:
            lines.append(f"Team {proj}: " + "; ".join(
                f"{m['name']}={m['pool']}/{m['model']}@{m.get('effort', '-')}"
                for m in team))
        elif tm.needs_prompt(reg, proj, stats):
            lines.append(tm.prompt_text(proj, stats))
            if record:
                tm.record_prompt(reg, proj)
                reg = tm.load_registry()
        elif tm.qualifies_for_prompt(stats):
            st = (reg.get("prompt_state") or {}).get(proj) or {}
            lines.append(f"NO_TEAM: {proj} (formation prompt {st.get('status', 'sent')} "
                         f"{st.get('prompted_at', '')}; not repeating)")
    return lines


def tool_team(args):
    project = args.get("project")
    if not project:
        return "Pass project=<absolute project path>."
    d = load_data()
    reg = tm.load_registry()
    team = tm.get_team(reg, project)
    if team:
        return f"Team for {project}:\n" + tm.format_roster(team)
    stats = tm.project_stats(d["sessions"], project)
    if tm.qualifies_for_prompt(stats):
        out = tm.prompt_text(project, stats)
        if tm.needs_prompt(reg, project, stats):
            tm.record_prompt(reg, project)
            out += "\n(prompt recorded; it will not repeat)"
        return out
    return (f"NO_TEAM: {project} has no team, and is under the prompt threshold "
            f"({stats['sessions']} sessions / {fmt(stats['total'])} tokens in 7d; "
            f"threshold is >{tm.PROMPT_MIN_SESSIONS} sessions or "
            f">{fmt(tm.PROMPT_MIN_TOKENS)} tokens).")


def tool_status(args):
    d = load_data()
    q = codex_quota(d["rl"])
    lines = ["BUDGET STATUS"]
    if q:
        lines.append(f"Codex (ChatGPT {q['plan']}): weekly window {q['used_percent']:.0f}% used, "
                     f"resets {q['resets_at']} (server-reported {q['reported_at']})")
    else:
        lines.append("Codex: no server quota report found in transcripts")
    lines.append(f"Codex burn: 24h {by_model_lines(d['w24'], 'codex')}; "
                 f"7d {by_model_lines(d['w7d'], 'codex')}")
    lines.append("Claude (Max plan): quota % is not published by Anthropic; burn only:")
    lines.append(f"  current 5h window: {by_model_lines(d['w5'], 'claude')}")
    lines.append(f"  last 24h: {by_model_lines(d['w24'], 'claude')}")
    lines.append(f"  last 7d: {by_model_lines(d['w7d'], 'claude')}")
    tl = team_lines(d)
    if tl:
        lines.append("Teams:")
        lines.extend("  " + l.replace("\n", "\n  ") for l in tl)
    recent = sorted(d["sessions"], key=lambda s: s["last"] or datetime.min.replace(tzinfo=timezone.utc))[-3:]
    if recent:
        lines.append("Most recent sessions:")
        for s in recent:
            eff = "/".join(sorted(s["efforts"])) or "-"
            lines.append(f"  {s['source']} {fmt(s['total'])} tok, out {fmt(s['out'])}, "
                         f"model {am.headline_model(s)}, effort {eff}, {s['cwd']}")
    return "\n".join(lines)


def _tool_check_core(args):
    source = (args.get("source") or "").lower()
    model = args.get("model") or "unspecified"
    effort = args.get("effort") or "unspecified"
    est = args.get("est_tokens") or 0
    d = load_data()
    if source == "codex":
        q = codex_quota(d["rl"])
        if not q:
            return "VERDICT: UNKNOWN - no Codex quota report in transcripts; run a Codex session first."
        pct = q["used_percent"]
        head = f"Codex weekly window: {pct:.0f}% used, resets {q['resets_at']}."
        if pct >= 95:
            return (f"VERDICT: STOP. {head} Do not start a new run. Defer until the reset, "
                    f"or fail over to Claude if its window allows.")
        if pct >= 80:
            return (f"VERDICT: DEGRADE. {head} If this run must proceed: effort down to medium "
                    f"or below, prefer the smaller model, compact context early, checkpoint often.")
        if pct >= 50:
            return (f"VERDICT: WARN. {head} Proceed, but avoid xhigh effort and multi-day "
                    f"sessions; the last 100% hit came from exactly that pattern.")
        return (f"VERDICT: OK. {head} Normal operation. (Calibration note: the week that hit "
                f"100% burned ~{fmt(CODEX_WEEKLY_RAW_TOKENS_AT_100)} raw tokens, cache-heavy; "
                f"your est. {fmt(est) if est else 'n/a'}.)")
    if source == "claude":
        burn5 = sum(n for (s, _), n in d["w5"].items() if s == "claude")
        burn7 = sum(n for (s, _), n in d["w7d"].items() if s == "claude")
        return (f"VERDICT: ADVISORY (Claude quota is not published in absolute tokens, so no % "
                f"can be computed). Current 5h window burn: {fmt(burn5)} "
                f"({by_model_lines(d['w5'], 'claude')}); 7d burn: {fmt(burn7)}. "
                f"Requested: model {model}, effort {effort}. Guidance: the observed burn "
                f"driver is long sessions re-reading large contexts - prefer fresh sessions, "
                f"compact early, and reserve frontier-model xhigh runs for work that needs them.")
    return "VERDICT: UNKNOWN - pass source='claude' or source='codex'."


def tool_check(args):
    """Team gate in front of the advisory check: NO_TEAM for a heavy
    unformed project (prompt surfaced once), MISMATCH / UNKNOWN_MEMBER
    for a declared member that does not match the registry, otherwise the
    core verdict with an identity note prepended."""
    project = args.get("project")
    note = None
    if project:
        d = load_data()
        reg = tm.load_registry()
        team = tm.get_team(reg, project)
        if team is None:
            stats = tm.project_stats(d["sessions"], project)
            if tm.qualifies_for_prompt(stats):
                out = "VERDICT: NO_TEAM. " + tm.prompt_text(project, stats).replace("NO_TEAM: ", "", 1)
                if tm.needs_prompt(reg, project, stats):
                    tm.record_prompt(reg, project)
                    out += "\n(prompt recorded; it will not repeat)"
                return out
            note = f"Team: none for {project} (under prompt threshold; anonymous run)."
        elif args.get("member"):
            status, detail = tm.verify_member(
                reg, project, args["member"],
                (args.get("source") or "").lower() or None,
                args.get("model"), args.get("effort"))
            if status in ("MISMATCH", "UNKNOWN_MEMBER"):
                return f"VERDICT: {status}. {detail}. Re-form the team or fix the declaration before running."
            note = f"Team: {status} - {detail}."
        else:
            note = (f"Team: {project} has {len(team)} member(s); declare member=<name> "
                    f"so burn accrues to a sub-account.")
    core = _tool_check_core(args)
    return (note + "\n" + core) if note else core


TOOLS = [
    dict(name="budget_status",
         description="Current agent budget status: Codex weekly quota (server-reported % and reset), Claude/Codex token burn in the 5h, 24h and 7d windows by model, and the most recent sessions. Call this before starting a long or expensive run.",
         inputSchema=dict(type="object", properties={})),
    dict(name="budget_check",
         description="Pre-run advisory check against the budget. Returns OK / WARN / DEGRADE / STOP with the reason and the recommended adjustment (effort down, model down, defer until reset, or fail over to the other pool). With project+member it first verifies the declared team member against the registry, and returns NO_TEAM for a heavy project with no team formed yet.",
         inputSchema=dict(type="object",
                          properties=dict(
                              source=dict(type="string", enum=["claude", "codex"],
                                          description="Which plan pool the run will draw from"),
                              model=dict(type="string", description="Model you plan to use"),
                              effort=dict(type="string", description="Planned reasoning effort (low/medium/high/xhigh)"),
                              est_tokens=dict(type="number", description="Estimated total tokens for the run, if known"),
                              project=dict(type="string", description="Absolute project path, to check against the team registry"),
                              member=dict(type="string", description="Your durable team-member name in that project, if a team is formed")),
                          required=["source"])),
    dict(name="budget_team",
         description="Team status for a project: the durable roster (member, pool, model, effort) if a team is formed, or NO_TEAM plus a draft roster inferred from measured usage if the project is heavy enough to need one. Teams are formed by the human, never automatically.",
         inputSchema=dict(type="object",
                          properties=dict(
                              project=dict(type="string", description="Absolute project path")),
                          required=["project"])),
]

HANDLERS = {"budget_status": tool_status, "budget_check": tool_check,
            "budget_team": tool_team}


def respond(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        method = req.get("method")
        id_ = req.get("id")
        if method == "initialize":
            respond(id_, dict(
                protocolVersion="2024-11-05",
                capabilities=dict(tools={}),
                serverInfo=dict(name="budgetor", version="0.2.0")))
        elif method == "notifications/initialized":
            pass
        elif method == "ping":
            respond(id_, {})
        elif method == "tools/list":
            respond(id_, dict(tools=TOOLS))
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            fn = HANDLERS.get(name)
            if not fn:
                respond(id_, error=dict(code=-32602, message=f"unknown tool {name}"))
                continue
            try:
                text = fn(params.get("arguments") or {})
                respond(id_, dict(content=[dict(type="text", text=text)]))
            except Exception as e:
                respond(id_, dict(content=[dict(type="text", text=f"budgetor error: {e}")],
                                  isError=True))
        elif id_ is not None:
            respond(id_, error=dict(code=-32601, message=f"method not found: {method}"))


if __name__ == "__main__":
    main()
