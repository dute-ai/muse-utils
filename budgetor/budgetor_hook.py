#!/usr/bin/env python3
"""budgetor_hook: hard enforcement for Budgetor (build step 5).

A Claude Code PreToolUse hook. Claude Code pipes the hook input JSON
(session_id, transcript_path, cwd, tool_name, tool_input) on stdin; this
script decides allow / block and exits 0 (allow) or 2 (block, reason on
stderr -- the blocking signal Claude Code honors, the same mechanism
subagent-budget ships). It is deterministic, stdlib only, and fail-open:
any error exits 0 so a broken hook can never brick a session.

What it enforces (v1):
- Per-member token caps from the team registry (teams.yaml, optional
  per-member `cap_5h` / `cap_7d` in tokens). Burn is attributed from the
  transcripts: sessions in the project whose pool + headline model match
  the member's registry entry, in the window. No cap set means no cap:
  the hook is observe-only until the human sets one.
- Nothing else blocks in v1. A member mismatch (declared member's model
  differs from the registry) is logged as a warning and allowed -- the
  team gate in budget_check already surfaces it, and blocking on it
  would risk false positives from model-string variants.

What it does not do:
- It does not run for Codex: the Codex CLI has no PreToolUse hook
  surface, so Codex enforcement stays the launcher gate + app
  self-check-in.
- It does not read the agent's self-report. Member identity comes from
  the session transcript itself: the member declared in that session's
  budget_check call, cross-checked against the registry. A session that
  has not checked in yet is allowed (the global check-in instruction
  tells it to); the hook is not the check-in.

Latency: a full transcript scan takes ~5s, so window totals are cached
for CACHE_TTL seconds in ~/agent-meter/.hook-cache.json.

Logging: blocks (and mismatch warnings) append one JSON line to
~/agent-meter/hook-decisions.jsonl. Allows are not logged -- a hook
fires on every tool call.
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
HOOK_DIR = os.path.join(os.path.expanduser("~"), "agent-meter")
CACHE_PATH = os.path.join(HOOK_DIR, "hook-cache.json")
DECISIONS_PATH = os.path.join(HOOK_DIR, "hook-decisions.jsonl")


def _log(record):
    try:
        os.makedirs(HOOK_DIR, exist_ok=True)
        with open(DECISIONS_PATH, "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def _cache_load():
    try:
        with open(CACHE_PATH) as f:
            c = json.load(f)
        if time.time() - c.get("ts", 0) < CACHE_TTL:
            return c
    except Exception:
        pass
    return None


def _cache_save(data):
    try:
        os.makedirs(HOOK_DIR, exist_ok=True)
        with open(CACHE_PATH, "w") as f:
            json.dump(data, f)
    except OSError:
        pass


def member_window_tokens(sessions, project, member, start, end):
    """Tokens in [start, end] attributable to one registry member:
    sessions in the project whose pool + headline model match the member.
    (Attribution is per-session, so a session shared across members is
    charged to the member whose model it ran on.)"""
    total = 0
    pool = member.get("pool")
    model = str(member.get("model") or "").rstrip("+")
    for s in sessions:
        if s["cwd"] != project or s["source"] != pool:
            continue
        if am.headline_model(s).rstrip("+") != model:
            continue
        if s["source"] == "claude":
            total += am.claude_window(s["path"], start, end).get(model, 0)
        else:
            prev = 0
            for ts, cum, m in s["events"] or []:
                if start <= ts <= end and m == model:
                    total += max(cum - prev, 0)
                prev = cum
    return total


def declared_member(transcript_path):
    """The member this session declared in its budget_check call, plus
    the session's dominant model from its usage lines. Returns
    (member_name or None, model or None)."""
    member = None
    by_model = {}
    if not transcript_path or not os.path.exists(transcript_path):
        return None, None
    try:
        with open(transcript_path, errors="replace") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                msg = d.get("message") or {}
                for block in msg.get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use" and \
                            block.get("name") in ("budget_check", "budget_team"):
                        m = (block.get("input") or {}).get("member")
                        if m:
                            member = m
                u = msg.get("usage")
                if u:
                    by_model[msg.get("model") or "?"] = \
                        by_model.get(msg.get("model") or "?", 0) + am.usage_total(u)
    except OSError:
        return None, None
    model = max(by_model, key=by_model.get) if by_model else None
    return member, model


def decide(payload):
    """Returns (allow: bool, reason: str or None). Never raises."""
    project = payload.get("cwd") or ""
    transcript = payload.get("transcript_path")
    if not project:
        return True, None
    try:
        reg = tm.load_registry()
    except Exception:
        return True, None
    team = tm.get_team(reg, project)
    if not team:
        return True, None
    member_name, session_model = declared_member(transcript)
    if not member_name:
        return True, None  # not checked in yet; the check-in prompt covers it
    member = next((m for m in team if m.get("name") == member_name), None)
    if member is None:
        return True, None  # unknown member: budget_check surfaces it; hook stays out
    if session_model and member.get("model"):
        if session_model.rstrip("+") != str(member["model"]).rstrip("+"):
            _log({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "outcome": "warn-mismatch", "project": project,
                  "member": member_name, "observed_model": session_model,
                  "registry_model": str(member["model"])})
    cap_5h = member.get("cap_5h")
    cap_7d = member.get("cap_7d")
    if not cap_5h and not cap_7d:
        return True, None  # observe-only until the human sets a cap
    cache = _cache_load()
    now = datetime.now(timezone.utc)
    if cache and cache.get("project") == project \
            and cache.get("member") == member_name:
        burn5 = cache.get("burn5")
        burn7 = cache.get("burn7")
    else:
        sessions = am.claude_sessions() + am.codex_sessions()
        burn5 = member_window_tokens(
            sessions, project, member, now - timedelta(hours=5), now)
        burn7 = member_window_tokens(
            sessions, project, member, now - timedelta(days=7), now)
        _cache_save({"ts": time.time(), "project": project,
                     "member": member_name, "burn5": burn5, "burn7": burn7})
    for cap, burn, label in ((cap_5h, burn5, "5h"), (cap_7d, burn7, "7d")):
        if cap and burn >= cap:
            reason = ("Budgetor STOP: %s (%s / %s @ %s) burned %s tokens "
                      "in the %s window, at/over its cap of %s. Compact and "
                      "checkpoint, then wait for the window to roll or ask "
                      "the human for a cap raise -- do not start new work."
                      % (member_name, member.get("pool"), member.get("model"),
                         member.get("effort"), am.fmt(burn), label, am.fmt(cap)))
            _log({"ts": now.isoformat(timespec="seconds"), "outcome": "block",
                  "project": project, "member": member_name,
                  "tool": payload.get("tool_name"), "window": label,
                  "burn": burn, "cap": cap})
            return False, reason
    return True, None


def main(argv):
    if argv and argv[0] == "--check":
        if len(argv) < 2:
            print("usage: budgetor_hook.py --check <payload.json>", file=sys.stderr)
            return 2
        with open(argv[1]) as f:
            payload = json.load(f)
        allow, reason = decide(payload)
        print("ALLOW" if allow else "BLOCK: " + (reason or ""))
        return 0 if allow else 2
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # fail-open on malformed input
    try:
        allow, reason = decide(payload)
    except Exception as e:  # fail-open on any internal error
        _log({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "outcome": "error", "error": str(e)})
        return 0
    if not allow:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
