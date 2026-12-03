#!/usr/bin/env python3
"""teams: durable per-project agent team registry for Budgetor.

Step 3 of the Budgetor build order (see budgetor-spec.md). A team is a
durable roster for one project -- NOT a set of subagents. Each member is a
registry entry with a fixed pool / model / effort, chosen at formation and
changed only by re-formation (between sessions, never mid-session, because
mid-session model/effort switches invalidate the prompt cache).

Registry file: ~/agent-meter/teams.yaml (override with $BUDGETOR_TEAMS_FILE).
Human-editable by design. This module reads/writes a small YAML subset
(maps, lists of maps, plain scalars) with the stdlib only, so the MCP
server keeps its stdlib-only property.

Identity binding (prototype): declare + verify. A session declares its
member name; verify_member() cross-checks the transcript-observed pool /
model / effort against the registry entry and flags mismatches.

NO_TEAM prompting: a project with real weight but no team prompts the
human ONCE to form one. Threshold: >10 sessions OR >100M tokens in 7 days.
The prompt is a pre-filled draft roster inferred from measured usage.
Prompt/dismissal state is recorded in the registry so it does not nag.
"""
import os
import sys
from datetime import datetime, timezone

REGISTRY_PATH = os.environ.get(
    "BUDGETOR_TEAMS_FILE",
    os.path.join(os.path.expanduser("~"), "agent-meter", "teams.yaml"))

PROMPT_MIN_SESSIONS = 10
PROMPT_MIN_TOKENS = 100_000_000

ROLES = ["lead", "implementer", "reviewer", "tester"]
ROLE_EFFORT = {"lead": "high", "implementer": "medium",
               "reviewer": "medium", "tester": "low"}


# ---------------------------------------------------------------- registry io

def empty_registry():
    return {"version": 1, "projects": {}, "prompt_state": {}}


def _parse_scalar(v):
    v = v.strip()
    if v in ("", "~", "null"):
        return None
    if (v.startswith('"') and v.endswith('"')) or \
       (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    try:
        return int(v)
    except ValueError:
        return v


def _dump_scalar(v):
    if v is None:
        return "~"
    if isinstance(v, int):
        return str(v)
    s = str(v)
    needs = (s == "" or s != s.strip() or ": " in s or " #" in s
             or s[0] in "#{}[],&*?|<>!%@`\"'-?:")
    if needs:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def load_registry(path=REGISTRY_PATH):
    """Load the registry YAML subset written by save_registry / hand edits
    in the same shape. Returns empty_registry() if the file is absent."""
    if not os.path.exists(path):
        return empty_registry()
    root = empty_registry()
    project = None        # current project path
    member = None         # current member dict
    section = None        # 'projects' | 'prompt_state'
    in_members = False
    with open(path, errors="replace") as f:
        for raw in f:
            if not raw.strip() or raw.strip().startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            line = raw.strip()
            if indent == 0:
                key, _, val = line.partition(":")
                if key in ("projects", "prompt_state"):
                    section = key
                elif key == "version":
                    root["version"] = _parse_scalar(val) or 1
                project = member = None
                in_members = False
                continue
            if section == "projects":
                if indent == 2 and line.endswith(":"):
                    project = _parse_scalar(line[:-1])
                    root["projects"][project] = {"members": []}
                    member = None
                    in_members = False
                elif indent == 4 and line.startswith("formed_at:"):
                    root["projects"][project]["formed_at"] = \
                        _parse_scalar(line.partition(":")[2])
                elif indent == 4 and line == "members:":
                    in_members = True
                elif in_members and indent == 6 and line.startswith("- "):
                    member = {}
                    root["projects"][project]["members"].append(member)
                    k, _, v = line[2:].partition(":")
                    member[k.strip()] = _parse_scalar(v)
                elif in_members and indent == 8 and member is not None:
                    k, _, v = line.partition(":")
                    member[k.strip()] = _parse_scalar(v)
            elif section == "prompt_state":
                if indent == 2 and line.endswith(":"):
                    project = _parse_scalar(line[:-1])
                    root["prompt_state"][project] = {}
                elif indent == 4 and project is not None:
                    k, _, v = line.partition(":")
                    root["prompt_state"][project][k.strip()] = _parse_scalar(v)
    return root


def save_registry(reg, path=REGISTRY_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = ["# Budgetor team registry -- human-editable. See budgetor-spec.md.",
           "version: %s" % _dump_scalar(reg.get("version", 1)), "projects:"]
    for proj in sorted(reg.get("projects", {})):
        entry = reg["projects"][proj]
        out.append("  %s:" % _dump_scalar(proj))
        out.append("    formed_at: %s" % _dump_scalar(entry.get("formed_at")))
        out.append("    members:")
        for m in entry.get("members", []):
            first = True
            for k in ("name", "role", "pool", "model", "effort", "context_scope",
                      "cap_5h", "cap_7d"):
                if k not in m or m[k] is None:
                    continue
                prefix = "      - " if first else "        "
                out.append("%s%s: %s" % (prefix, k, _dump_scalar(m[k])))
                first = False
    out.append("prompt_state:")
    for proj in sorted(reg.get("prompt_state", {})):
        st = reg["prompt_state"][proj]
        out.append("  %s:" % _dump_scalar(proj))
        for k in ("status", "prompted_at"):
            if st.get(k) is not None:
                out.append("    %s: %s" % (k, _dump_scalar(st[k])))
    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")


# ------------------------------------------------------------------- queries

def get_team(reg, project):
    entry = (reg.get("projects") or {}).get(project)
    if not entry or not entry.get("members"):
        return None
    return entry["members"]


def project_stats(sessions, project, days=7):
    """Aggregate measured usage for one project from meter sessions."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    mine = [s for s in sessions if s["cwd"] == project
            and s["last"] and s["last"] >= cutoff]
    by_combo = {}
    for s in mine:
        for model, n in s["by_model"].items():
            key = (s["source"], model)
            c = by_combo.setdefault(key, {"tokens": 0, "efforts": set()})
            c["tokens"] += n
            c["efforts"] |= s["efforts"]
    return {"sessions": len(mine),
            "total": sum(s["total"] for s in mine),
            "by_combo": by_combo}


def qualifies_for_prompt(stats):
    return (stats["sessions"] > PROMPT_MIN_SESSIONS
            or stats["total"] > PROMPT_MIN_TOKENS)


def needs_prompt(reg, project, stats):
    if get_team(reg, project):
        return False
    if (reg.get("prompt_state") or {}).get(project):
        return False
    return qualifies_for_prompt(stats)


def record_prompt(reg, project, status="prompted", path=REGISTRY_PATH):
    reg.setdefault("prompt_state", {})[project] = {
        "status": status,
        "prompted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    save_registry(reg, path)


# -------------------------------------------------------------- draft roster

def draft_roster(stats):
    """Pre-filled formation proposal from measured usage: distinct
    (pool, model) combos by burn, mapped to roles in order. Effort keeps
    the observed effort when it is not xhigh (xhigh is the burn pattern
    that caused the Nov 30 hit, so the draft caps it at high)."""
    combos = sorted(stats["by_combo"].items(), key=lambda kv: -kv[1]["tokens"])
    members = []
    for i, ((pool, model), c) in enumerate(combos[:len(ROLES)]):
        role = ROLES[i]
        observed = sorted(c["efforts"])
        effort = ROLE_EFFORT[role]
        if observed:
            effort = observed[0] if observed[0] != "xhigh" else "high"
            if role == "lead" and observed[0] == "xhigh":
                effort = "high"
        members.append({"name": role, "role": role, "pool": pool,
                        "model": model, "effort": effort})
    return members


def format_roster(members):
    return "\n".join(
        "  - %s: %s / %s @ %s (%s)" % (m["name"], m["pool"], m["model"],
                                       m.get("effort", "-"), m["role"])
        for m in members)


def prompt_text(project, stats):
    return ("NO_TEAM: project %s has %d sessions / %s tokens in 7d but no "
            "team formed. Draft roster from measured usage:\n%s\n"
            "Approve, edit, or dismiss -- no team is formed automatically."
            % (project, stats["sessions"], _fmt(stats["total"]),
               format_roster(draft_roster(stats))))


def _fmt(n):
    if n >= 1_000_000:
        return "%.1fM" % (n / 1_000_000)
    if n >= 1_000:
        return "%.1fK" % (n / 1_000)
    return str(n)


# ---------------------------------------------------------- identity binding

def verify_member(reg, project, member_name, source=None, model=None,
                  effort=None):
    """Declare + verify: cross-check observed pool/model/effort against
    the registry entry. Returns (status, detail): OK, MISMATCH,
    UNKNOWN_MEMBER, NO_TEAM, UNVERIFIED (nothing observed to check)."""
    team = get_team(reg, project)
    if team is None:
        return ("NO_TEAM", "no team formed for %s" % project)
    member = next((m for m in team if m.get("name") == member_name), None)
    if member is None:
        return ("UNKNOWN_MEMBER",
                "%s is not a member of the %s team (members: %s)"
                % (member_name, project,
                   ", ".join(m.get("name", "?") for m in team)))
    diffs = []
    if source and member.get("pool") and source != member["pool"]:
        diffs.append("pool: declared %s, registry %s" % (source, member["pool"]))
    if model and member.get("model"):
        if model.rstrip("+") != str(member["model"]).rstrip("+"):
            diffs.append("model: observed %s, registry %s"
                         % (model, member["model"]))
    if effort and effort not in ("unspecified", "-") and member.get("effort"):
        if effort != member["effort"]:
            diffs.append("effort: observed %s, registry %s"
                         % (effort, member["effort"]))
    if diffs:
        return ("MISMATCH", "; ".join(diffs))
    if not (source or model or effort):
        return ("UNVERIFIED", "member exists; nothing observed to check")
    return ("OK", "%s matches registry (%s / %s @ %s)"
            % (member_name, member.get("pool"), member.get("model"),
               member.get("effort")))


def form_team(reg, project, members, path=REGISTRY_PATH):
    reg.setdefault("projects", {})[project] = {
        "formed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "members": members}
    (reg.get("prompt_state") or {}).pop(project, None)
    save_registry(reg, path)


# ----------------------------------------------------------------------- CLI

def _load_sessions():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import agent_meter as am
    return am.claude_sessions() + am.codex_sessions()


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Budgetor team registry")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list")
    p = sub.add_parser("check")
    p.add_argument("--project", required=True)
    p = sub.add_parser("propose")
    p.add_argument("--project", required=True)
    p = sub.add_parser("dismiss")
    p.add_argument("--project", required=True)
    p = sub.add_parser("form")
    p.add_argument("--project", required=True)
    p.add_argument("--member", action="append", required=True,
                   help="name:role:pool:model:effort (repeatable)")
    p = sub.add_parser("verify")
    p.add_argument("--project", required=True)
    p.add_argument("--member", required=True)
    p.add_argument("--source")
    p.add_argument("--model")
    p.add_argument("--effort")
    args = ap.parse_args(argv)

    reg = load_registry()
    if args.cmd == "list":
        if not reg["projects"]:
            print("no teams formed yet")
        for proj, entry in sorted(reg["projects"].items()):
            print("%s (formed %s)" % (proj, entry.get("formed_at")))
            print(format_roster(entry["members"]))
        return 0
    if args.cmd == "check":
        team = get_team(reg, args.project)
        if team:
            print("team formed for %s:" % args.project)
            print(format_roster(team))
        else:
            stats = project_stats(_load_sessions(), args.project)
            if qualifies_for_prompt(stats):
                print(prompt_text(args.project, stats))
            else:
                print("NO_TEAM: %s has no team, and is under the prompt "
                      "threshold (%d sessions / %s tokens in 7d)"
                      % (args.project, stats["sessions"], _fmt(stats["total"])))
        return 0
    if args.cmd == "propose":
        stats = project_stats(_load_sessions(), args.project)
        print(prompt_text(args.project, stats))
        if needs_prompt(reg, args.project, stats):
            record_prompt(reg, args.project)
            print("(prompt recorded; it will not repeat)")
        return 0
    if args.cmd == "dismiss":
        record_prompt(reg, args.project, status="dismissed")
        print("dismissed team prompt for %s" % args.project)
        return 0
    if args.cmd == "form":
        members = []
        for spec in args.member:
            parts = spec.split(":")
            if len(parts) != 5:
                print("bad --member %r, want name:role:pool:model:effort" % spec)
                return 2
            name, role, pool, model, effort = parts
            members.append({"name": name, "role": role, "pool": pool,
                            "model": model, "effort": effort})
        form_team(reg, args.project, members)
        print("team formed for %s:" % args.project)
        print(format_roster(members))
        return 0
    if args.cmd == "verify":
        status, detail = verify_member(reg, args.project, args.member,
                                       args.source, args.model, args.effort)
        print("%s: %s" % (status, detail))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
