#!/usr/bin/env python3
"""Tests for budgetor_hook.py. Fixtures live in a temp HOME so nothing
touches the real transcripts or registry: a fake Claude transcript with
usage lines + a budget_check declaration, and a teams.yaml with caps."""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "budgetor_hook.py")
PROJECT = "/tmp/fixture-proj"


def make_fixture(cap_5h=None, session_model="claude-opus-5-5",
                 registry_model="claude-opus-5-5", member="implementer"):
    tmp = tempfile.mkdtemp()
    home = tmp
    proj_dir = os.path.join(home, ".claude", "projects", "-tmp-fixture-proj")
    os.makedirs(proj_dir)
    transcript = os.path.join(proj_dir, "sess.jsonl")
    now = datetime.now(timezone.utc).isoformat()
    lines = []
    for i in range(3):
        lines.append({"timestamp": now, "cwd": PROJECT,
                      "message": {"id": f"m{i}", "model": session_model,
                                  "usage": {"input_tokens": 1000,
                                            "output_tokens": 500,
                                            "cache_read_input_tokens": 200000}}})
    lines.append({"timestamp": now, "cwd": PROJECT,
                  "message": {"content": [
                      {"type": "tool_use", "name": "budget_check",
                       "input": {"member": member, "source": "claude",
                                 "model": session_model}}]}})
    with open(transcript, "w") as f:
        for l in lines:
            f.write(json.dumps(l) + "\n")
    reg_dir = os.path.join(home, "agent-meter")
    os.makedirs(reg_dir)
    cap_line = f"\n        cap_5h: {cap_5h}" if cap_5h else ""
    with open(os.path.join(reg_dir, "teams.yaml"), "w") as f:
        f.write(f"""version: 1
projects:
  {PROJECT}:
    formed_at: 2026-12-03T00:00:00+00:00
    members:
      - name: {member}
        role: implementer
        pool: claude
        model: {registry_model}
        effort: medium{cap_line}
prompt_state:
""")
    return tmp, transcript


def run_hook(tmp, transcript, cwd=PROJECT, raw=None):
    env = dict(os.environ, HOME=tmp,
               BUDGETOR_TEAMS_FILE=os.path.join(tmp, "agent-meter", "teams.yaml"))
    payload = raw if raw is not None else json.dumps(
        {"session_id": "s1", "transcript_path": transcript,
         "cwd": cwd, "tool_name": "Read", "tool_input": {}})
    r = subprocess.run([sys.executable, HOOK], input=payload,
                       capture_output=True, text=True, env=env, timeout=120)
    return r


def check(name, cond, extra=""):
    print(("  ok: " if cond else "  FAIL: ") + name + ("" if cond else " " + extra))
    return 0 if cond else 1


fails = 0

# (a) no cap set -> allow (exit 0)
tmp, tr = make_fixture()
r = run_hook(tmp, tr)
fails += check("no cap -> allow", r.returncode == 0, f"exit={r.returncode} {r.stderr}")

# (b) cap below burn (3 x 201,500 = 604,500) -> block (exit 2, reason on stderr)
tmp, tr = make_fixture(cap_5h=100000)
r = run_hook(tmp, tr)
fails += check("cap exceeded -> block exit 2",
               r.returncode == 2, f"exit={r.returncode} {r.stderr}")
fails += check("block reason names member and cap",
               "Budgetor STOP" in r.stderr and "implementer" in r.stderr, r.stderr)
decisions = os.path.join(tmp, "agent-meter", "hook-decisions.jsonl")
fails += check("block is logged",
               os.path.exists(decisions) and '"outcome": "block"' in open(decisions).read())

# (c) cap above burn -> allow
tmp, tr = make_fixture(cap_5h=1000000)
r = run_hook(tmp, tr)
fails += check("under cap -> allow", r.returncode == 0, f"exit={r.returncode}")

# (d) no team for project -> allow
tmp, tr = make_fixture()
r = run_hook(tmp, tr, cwd="/tmp/other-proj")
fails += check("no team -> allow", r.returncode == 0, f"exit={r.returncode}")

# (e) malformed stdin -> fail-open (exit 0)
tmp, tr = make_fixture()
r = run_hook(tmp, tr, raw="not json")
fails += check("malformed input -> fail-open", r.returncode == 0,
               f"exit={r.returncode}")

# (f) model mismatch -> warn, allow
tmp, tr = make_fixture(session_model="claude-fable-5-2")
r = run_hook(tmp, tr)
fails += check("mismatch -> allow", r.returncode == 0, f"exit={r.returncode}")
decisions = os.path.join(tmp, "agent-meter", "hook-decisions.jsonl")
fails += check("mismatch warning logged",
               os.path.exists(decisions)
               and '"outcome": "warn-mismatch"' in open(decisions).read())

print("tests: %s" % ("FAIL" if fails else "pass"))
sys.exit(1 if fails else 0)
