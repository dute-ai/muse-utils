#!/usr/bin/env python3
"""launcher: start a Budgetor team member as a top-level session.

Step 3.5 of the Budgetor build order. A team member (teams.py registry)
is a durable identity, not a process; this is what instantiates one when
work is assigned:

- Pre-flight: budget_check for the member (registry pool/model/effort).
  STOP / NO_TEAM / MISMATCH refuses the launch.
- Launch: a NEW top-level session in the project directory, with the
  member's model + effort set at launch time (never switched mid-session).
  Modes: `headless` (one assigned task, runs to completion) and `tmux`
  (interactive, long-lived, attachable). App (GUI) sessions cannot be
  launched externally -- those stay human-started + self-check-in.
- Binding: every launch is appended to ~/agent-meter/launches.jsonl.
  Claude sessions get a launcher-generated --session-id, so the binding
  is exact; Codex rollouts are matched post-hoc by start time + cwd.

The opening prompt stamps the member identity and instructs the session
to check in via budget_team / budget_check before doing the task.
"""
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["PATH"] = ("/opt/homebrew/bin:" + os.path.expanduser("~/.local/bin")
                      + ":" + os.environ.get("PATH", ""))
import teams as tm
import budgetor_mcp as bm

HOME = os.path.expanduser("~")
LAUNCH_LOG = os.environ.get(
    "BUDGETOR_LAUNCH_LOG", os.path.join(HOME, "agent-meter", "launches.jsonl"))
LOG_DIR = os.path.join(HOME, "agent-meter", "launches")
TMUX = "/opt/homebrew/bin/tmux"


def member_prompt(member, project, task):
    return (
        "You are {name}, the {role} on the durable Budgetor team for the "
        "project at {project}. Your configuration is fixed for this "
        "session: pool={pool}, model={model}, effort={effort}. Do not "
        "change model or effort mid-session.\n\n"
        "Before starting the task, check in: call the budgetor tool "
        "budget_team with project=\"{project}\", then budget_check with "
        "source=\"{pool}\", model=\"{model}\", effort=\"{effort}\", "
        "project=\"{project}\", member=\"{name}\". Follow its verdict; "
        "if it says STOP, NO_TEAM, or MISMATCH, do not proceed -- report "
        "the verdict instead.\n\n"
        "Task: {task}"
    ).format(name=member["name"], role=member.get("role", member["name"]),
             project=project, pool=member["pool"], model=member["model"],
             effort=member.get("effort", "medium"), task=task)


def build_argv(member, prompt, mode, session_id):
    model, effort = member["model"], member.get("effort", "medium")
    if member["pool"] == "claude":
        base = ["claude", "--model", str(model), "--effort", str(effort),
                "--session-id", session_id]
        return base + (["-p", prompt] if mode == "headless" else [prompt])
    if member["pool"] == "codex":
        cfg = 'model_reasoning_effort="%s"' % effort
        if mode == "headless":
            return ["codex", "exec", "-m", str(model), "-c", cfg, prompt]
        return ["codex", "-m", str(model), "-c", cfg, prompt]
    raise ValueError("unknown pool %r" % member["pool"])


def preflight(project, member):
    verdict = bm.tool_check({
        "source": member["pool"], "model": str(member["model"]),
        "effort": member.get("effort"), "project": project,
        "member": member["name"]})
    first = verdict.splitlines()[0] if verdict else ""
    refused = any(tag in first for tag in
                  ("STOP", "NO_TEAM", "MISMATCH", "UNKNOWN_MEMBER"))
    return refused, verdict


def record(entry):
    os.makedirs(os.path.dirname(LAUNCH_LOG), exist_ok=True)
    with open(LAUNCH_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _codex_rollout_after(start_ts, project):
    import glob
    best = None
    for path in glob.glob(os.path.join(
            HOME, ".codex", "sessions", "*", "*", "*", "*.jsonl")):
        try:
            if os.path.getmtime(path) < start_ts:
                continue
            with open(path, errors="replace") as f:
                head = f.readline()
            meta = json.loads(head).get("payload") or {}
            if meta.get("cwd") == project:
                if best is None or os.path.getmtime(path) > best[1]:
                    best = (meta.get("id"), os.path.getmtime(path), path)
        except Exception:
            continue
    return best


def launch(project, member_name, task, mode="headless", dry_run=False):
    reg = tm.load_registry()
    team = tm.get_team(reg, project)
    if team is None:
        return {"ok": False, "error": "NO_TEAM: no team formed for %s" % project}
    member = next((m for m in team if m.get("name") == member_name), None)
    if member is None:
        return {"ok": False,
                "error": "UNKNOWN_MEMBER: %s not on the %s team" % (member_name, project)}
    prompt = member_prompt(member, project, task)
    session_id = str(uuid.uuid4()) if member["pool"] == "claude" else None
    argv = build_argv(member, prompt, mode, session_id or "")
    if dry_run:
        return {"ok": True, "dry_run": True, "argv": argv, "prompt": prompt,
                "member": member}
    refused, verdict = preflight(project, member)
    if refused:
        return {"ok": False, "error": "pre-flight refused", "verdict": verdict}
    entry = {"launched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "project": project, "member": member_name, "pool": member["pool"],
             "model": str(member["model"]), "effort": member.get("effort"),
             "mode": mode, "task": task, "session_id": session_id}
    start = time.time()
    if mode == "terminal":
        # Claude Code credentials live in the macOS login keychain, which
        # SSH-spawned processes (including SSH-spawned tmux) cannot reach:
        # OAuth refresh fails with "session expired". A process spawned by
        # Terminal.app runs in the GUI login session and works. So write a
        # spec + runner script and have Terminal execute the headless
        # launch; poll for its completion marker.
        os.makedirs(LOG_DIR, exist_ok=True)
        tag = uuid.uuid4().hex[:12]
        spec_path = os.path.join(LOG_DIR, "pending-%s.json" % tag)
        done_path = spec_path + ".done"
        runner_path = os.path.join(LOG_DIR, "run-%s.sh" % tag)
        with open(spec_path, "w") as f:
            json.dump({"project": project, "member": member_name,
                       "task": task, "mode": "headless"}, f)
        with open(runner_path, "w") as f:
            f.write("#!/bin/zsh\npython3 %s start --from-json %s\n"
                    "echo done > %s\n" % (
                        shlex.quote(os.path.abspath(__file__)),
                        shlex.quote(spec_path), shlex.quote(done_path)))
        os.chmod(runner_path, 0o755)
        r = subprocess.run(["/usr/bin/osascript", "-e",
                            'tell application "Terminal" to do script "%s"'
                            % runner_path], capture_output=True, text=True)
        if r.returncode != 0:
            return {"ok": False,
                    "error": "Terminal launch failed: %s" % r.stderr.strip()}
        deadline = start + 900
        while time.time() < deadline:
            if os.path.exists(done_path):
                break
            time.sleep(2)
        inner = None
        if os.path.exists(LAUNCH_LOG):
            with open(LAUNCH_LOG) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if (e.get("member") == member_name
                            and e.get("mode") == "headless"
                            and e.get("launched_at", "") >= entry["launched_at"]):
                        inner = e
        if inner is None:
            return {"ok": False,
                    "error": "terminal launch timed out or recorded nothing"}
        inner = dict(inner, via="terminal")
        return {"ok": inner.get("status") == "done", "entry": inner,
                "verdict": verdict, "log": inner.get("log")}
    if mode == "tmux":
        name = "bud-%s-%s" % (os.path.basename(project.rstrip("/")) or "proj",
                              member_name)
        name = "".join(c if c.isalnum() or c in "-_" else "-" for c in name)
        cmd = " ".join(shlex.quote(a) for a in argv)
        r = subprocess.run([TMUX, "new-session", "-d", "-s", name,
                            "-c", project, cmd],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return {"ok": False, "error": "tmux failed: %s" % r.stderr.strip()}
        entry.update(status="running", tmux_session=name)
        record(entry)
        return {"ok": True, "tmux_session": name, "entry": entry,
                "verdict": verdict}
    os.makedirs(LOG_DIR, exist_ok=True)
    log_name = "%s-%s.log" % (datetime.now().strftime("%Y%m%d-%H%M%S"), member_name)
    log_path = os.path.join(LOG_DIR, log_name)
    with open(log_path, "w") as log:
        r = subprocess.run(argv, cwd=project, stdout=log,
                           stderr=subprocess.STDOUT)
    entry.update(status="done" if r.returncode == 0 else "failed",
                 exit_code=r.returncode, log=log_path,
                 duration_s=round(time.time() - start, 1))
    if member["pool"] == "codex":
        found = _codex_rollout_after(start - 2, project)
        if found:
            entry["session_id"] = found[0]
            entry["rollout"] = found[2]
    if member["pool"] == "claude" and session_id:
        import glob
        hits = glob.glob(os.path.join(
            HOME, ".claude", "projects", "*", session_id + ".jsonl"))
        entry["transcript"] = hits[0] if hits else None
    record(entry)
    return {"ok": r.returncode == 0, "entry": entry, "verdict": verdict,
            "log": log_path}


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Budgetor member launcher")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start")
    p.add_argument("--project")
    p.add_argument("--member")
    p.add_argument("--task")
    p.add_argument("--mode", choices=["headless", "tmux", "terminal"],
                   default="headless")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--from-json",
                   help="JSON file with project/member/task/mode "
                        "(used by terminal-mode runner scripts)")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    if args.cmd == "start" and args.from_json:
        with open(args.from_json) as f:
            spec = json.load(f)
        args.project, args.member = spec["project"], spec["member"]
        args.task, args.mode = spec["task"], spec.get("mode", "headless")
    if args.cmd == "start" and not (args.project and args.member and args.task):
        ap.error("start requires --project, --member and --task "
                 "(or --from-json)")
    if args.cmd == "list":
        if not os.path.exists(LAUNCH_LOG):
            print("no launches recorded")
            return 0
        with open(LAUNCH_LOG) as f:
            rows = [json.loads(l) for l in f if l.strip()]
        for e in rows[-10:]:
            print("%s  %s  %s/%s@%s  %s  %s" % (
                e["launched_at"], e.get("status", "?"), e["pool"],
                e["model"], e.get("effort"), e["member"],
                (e.get("tmux_session") or e.get("session_id") or "")[:40]))
        return 0
    res = launch(args.project, args.member, args.task, args.mode, args.dry_run)
    if res.get("dry_run"):
        print("DRY RUN -- would launch:")
        print("  " + " ".join(shlex.quote(a) for a in res["argv"]))
        return 0
    if not res["ok"]:
        print("LAUNCH REFUSED/FAILED: %s" % (
            res.get("error") or "session exited with status %s (log: %s)"
            % (res.get("entry", {}).get("status"), res.get("log"))))
        if res.get("verdict"):
            print(res["verdict"])
        return 1
    e = res["entry"]
    print("launched %s (%s/%s@%s) mode=%s status=%s" % (
        e["member"], e["pool"], e["model"], e.get("effort"), e["mode"],
        e.get("status")))
    if e.get("tmux_session"):
        print("tmux session: %s (attach: tmux attach -t %s)"
              % (e["tmux_session"], e["tmux_session"]))
    if e.get("session_id"):
        print("session_id: %s" % e["session_id"])
    if res.get("log"):
        print("log: %s" % res["log"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
