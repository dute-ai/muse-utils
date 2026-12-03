#!/usr/bin/env python3
"""agent-meter: read-only token metering for local Claude Code + Codex sessions.

Reports token burn per session, per project, per model, and per time
window. Dimensions:
- model: usage is aggregated per model; a session's headline model is its
  dominant one by tokens (switches shown with +).
- effort: Codex stamps reasoning_effort per turn (recorded verbatim).
  Claude does not stamp effort, but its transcripts carry thinking_tokens,
  which is effort's measurable footprint; reasoning/thinking tokens get
  their own column for both tools.
Dedupe: Claude repeats usage per content block -> count once per message
id. Codex token_count events are cumulative -> session totals from the
last event, window/model attribution from deltas between events.
"""
import argparse
import glob
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
CLAUDE_GLOB = os.path.join(HOME, ".claude", "projects", "*", "*.jsonl")
CODEX_GLOB = os.path.join(HOME, ".codex", "sessions", "*", "*", "*", "*.jsonl")


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def fmt(n):
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


def usage_total(u):
    return (u.get("input_tokens", 0) + u.get("output_tokens", 0)
            + u.get("cache_creation_input_tokens", 0)
            + u.get("cache_read_input_tokens", 0))


def claude_sessions():
    sessions = []
    for path in glob.glob(CLAUDE_GLOB):
        seen_ids = set()
        tot = dict(inp=0, out=0, cw=0, cr=0, think=0)
        by_model = defaultdict(int)
        cwd = None
        first = last = None
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    if '"usage"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    msg = d.get("message") or {}
                    u = msg.get("usage")
                    if not u:
                        continue
                    mid = msg.get("id")
                    if mid:
                        if mid in seen_ids:
                            continue
                        seen_ids.add(mid)
                    tot["inp"] += u.get("input_tokens", 0)
                    tot["out"] += u.get("output_tokens", 0)
                    tot["cw"] += u.get("cache_creation_input_tokens", 0)
                    tot["cr"] += u.get("cache_read_input_tokens", 0)
                    det = u.get("output_tokens_details") or {}
                    tot["think"] += det.get("thinking_tokens", 0)
                    by_model[msg.get("model") or "?"] += usage_total(u)
                    cwd = d.get("cwd") or cwd
                    ts = parse_ts(d.get("timestamp", ""))
                    if ts:
                        first = ts if first is None or ts < first else first
                        last = ts if last is None or ts > last else last
        except OSError:
            continue
        total = tot["inp"] + tot["out"] + tot["cw"] + tot["cr"]
        if total == 0:
            continue
        sessions.append(dict(source="claude", path=path, cwd=cwd or "?",
                             by_model=dict(by_model), efforts=set(),
                             first=first, last=last, **tot, total=total,
                             events=None))
    return sessions


LATEST_RL = {"ts": None, "rl": None}


def codex_sessions():
    sessions = []
    for path in glob.glob(CODEX_GLOB):
        cwd = None
        model = None
        efforts = set()
        by_model = defaultdict(int)
        first = last = None
        final = None
        events = []  # (ts, cumulative_total, model_at_event)
        prev_cum = 0
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    ts = parse_ts(d.get("timestamp", ""))
                    if ts:
                        first = ts if first is None or ts < first else first
                        last = ts if last is None or ts > last else last
                    t = d.get("type")
                    p = d.get("payload") or {}
                    if t == "session_meta":
                        cwd = p.get("cwd") or cwd
                    elif t == "turn_context":
                        cwd = p.get("cwd") or cwd
                        model = p.get("model") or model
                        st = ((p.get("collaboration_mode") or {}).get("settings") or {})
                        if st.get("reasoning_effort"):
                            efforts.add(st["reasoning_effort"])
                    elif t == "event_msg" and p.get("type") == "token_count":
                        rl = p.get("rate_limits") or (p.get("info") or {}).get("rate_limits")
                        if rl and ts and (LATEST_RL["ts"] is None or ts > LATEST_RL["ts"]):
                            LATEST_RL.update(ts=ts, rl=rl)
                        tu = (p.get("info") or {}).get("total_token_usage")
                        if tu:
                            final = tu
                            cum = tu.get("total_tokens", 0)
                            by_model[model or "?"] += max(cum - prev_cum, 0)
                            prev_cum = cum
                            if ts:
                                events.append((ts, cum, model or "?"))
        except OSError:
            continue
        if not final:
            continue
        inp = final.get("input_tokens", 0)
        cached = final.get("cached_input_tokens", 0)
        think = final.get("reasoning_output_tokens", 0)
        out = final.get("output_tokens", 0) + think
        sessions.append(dict(source="codex", path=path, cwd=cwd or "?",
                             by_model=dict(by_model), efforts=efforts,
                             first=first, last=last,
                             inp=inp - cached, out=out, cw=0, cr=cached,
                             think=think, total=inp + out, events=events))
    return sessions


def window_tokens(sessions, start, end):
    """(source, model) -> tokens in [start, end]."""
    per = defaultdict(int)
    for s in sessions:
        if s["source"] == "claude":
            for model, n in claude_window(s["path"], start, end).items():
                per[("claude", model)] += n
        else:
            prev = 0
            for ts, cum, model in s["events"] or []:
                if start <= ts <= end:
                    per[("codex", model)] += max(cum - prev, 0)
                prev = cum
    return per


def claude_window(path, start, end):
    seen = set()
    per = defaultdict(int)
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                ts = parse_ts(d.get("timestamp", ""))
                if not ts or not (start <= ts <= end):
                    continue
                msg = d.get("message") or {}
                u = msg.get("usage")
                if not u:
                    continue
                mid = msg.get("id")
                if mid:
                    if mid in seen:
                        continue
                    seen.add(mid)
                per[msg.get("model") or "?"] += usage_total(u)
    except OSError:
        pass
    return per


def headline_model(s):
    if not s["by_model"]:
        return "?"
    top = max(s["by_model"], key=s["by_model"].get)
    return top + ("+" if len(s["by_model"]) > 1 else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    sessions = claude_sessions() + codex_sessions()
    now = datetime.now(timezone.utc)
    local = datetime.now().astimezone()
    cutoff = now - timedelta(days=args.days)
    recent = [s for s in sessions if s["last"] and s["last"] >= cutoff]

    w5 = window_tokens(sessions, now - timedelta(hours=5), now)
    w24 = window_tokens(sessions, now - timedelta(hours=24), now)

    by_project = defaultdict(lambda: dict(total=0, sessions=0, by_model=defaultdict(int)))
    for s in recent:
        p = by_project[s["cwd"]]
        p["total"] += s["total"]
        p["sessions"] += 1
        for m, n in s["by_model"].items():
            p["by_model"][f"{s['source']}:{m}"] += n

    if args.json:
        out = dict(
            generated_at=now.isoformat(),
            window_5h={f"{k[0]}:{k[1]}": v for k, v in w5.items()},
            window_24h={f"{k[0]}:{k[1]}": v for k, v in w24.items()},
            sessions=[dict(source=s["source"], cwd=s["cwd"],
                           models=s["by_model"], efforts=sorted(s["efforts"]),
                           first=s["first"].isoformat() if s["first"] else None,
                           last=s["last"].isoformat() if s["last"] else None,
                           input=s["inp"], output=s["out"], thinking=s["think"],
                           cache_write=s["cw"], cache_read=s["cr"],
                           total=s["total"]) for s in recent],
            projects={k: dict(total=v["total"], sessions=v["sessions"],
                              by_model=dict(v["by_model"]))
                      for k, v in by_project.items()})
        print(json.dumps(out, indent=1))
        return

    print(f"agent-meter  {local.strftime('%a %Y-%m-%d %H:%M %Z')}")
    print("-" * 68)
    if LATEST_RL["rl"]:
        rl = LATEST_RL["rl"]
        pr = rl.get("primary") or {}
        reset = pr.get("resets_at")
        reset_s = (datetime.fromtimestamp(reset).astimezone().strftime("%a %b %d %H:%M")
                   if reset else "?")
        print(f"codex quota (plan: {rl.get('plan_type')}): weekly window "
              f"{pr.get('used_percent', 0):.0f}% used, resets {reset_s} "
              f"(server-reported {LATEST_RL['ts'].astimezone().strftime('%b %d %H:%M')})")
    print("claude quota: not exposed in transcripts; Anthropic publishes "
          "multipliers only (see Settings > Usage in Claude for live %)")
    for label, w in (("last 5h", w5), ("last 24h", w24)):
        tot = sum(w.values())
        parts = "  ".join(f"{src}:{mdl} {fmt(n)}" for (src, mdl), n
                           in sorted(w.items(), key=lambda kv: -kv[1]) if n)
        print(f"{label:<9} total {fmt(tot):>8}   {parts}")
    print()
    print(f"Top sessions (last {args.days}d)")
    print(f"  {'src':<6} {'total':>8} {'out':>7} {'think':>7} {'dur':>5}  "
          f"{'project':<24} {'model':<18} effort")
    for s in sorted(recent, key=lambda s: -s["total"])[:args.top]:
        dur = ""
        if s["first"] and s["last"]:
            dur = f"{(s['last']-s['first']).total_seconds()/60:.0f}m"
        eff = "/".join(sorted(s["efforts"])) or "-"
        print(f"  {s['source']:<6} {fmt(s['total']):>8} {fmt(s['out']):>7} "
              f"{fmt(s['think']):>7} {dur:>5}  {os.path.basename(s['cwd'])[:24]:<24} "
              f"{headline_model(s):<18} {eff}")
    print()
    print(f"By project (last {args.days}d)")
    for cwd, p in sorted(by_project.items(), key=lambda kv: -kv[1]["total"])[:args.top]:
        models = "  ".join(f"{m} {fmt(n)}" for m, n in
                            sorted(p["by_model"].items(), key=lambda kv: -kv[1])[:3])
        print(f"  {fmt(p['total']):>8}  {p['sessions']:>3} sessions  {cwd}")
        print(f"           {models}")
    grand = sum(s["total"] for s in recent)
    print(f"\nTotal last {args.days}d: {fmt(grand)} tokens across {len(recent)} sessions")


if __name__ == "__main__":
    main()
