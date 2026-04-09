#!/usr/bin/env python3
"""
claude-heartbeat — Proactive recurring checks for Claude Code sessions.

A lightweight cron scheduler with a Python gatekeeper and tmux-based execution.
Zero LLM tokens for idle runs. Routes due tasks to Claude Code sessions via tmux.

Usage:
    python3 heartbeat.py              # normal run (from crontab)
    python3 heartbeat.py --dry-run    # show what would happen, send nothing
    python3 heartbeat.py --now        # ignore intervals, run all enabled tasks
    python3 heartbeat.py --status     # print current state and next due times

Config:
    Reads heartbeat.config.json from the same directory as this script.
    Run install.sh to generate config interactively.

License: MIT
"""

import sys
import os
import json
import time
import fcntl
import hashlib
import subprocess
import re
from datetime import datetime
from pathlib import Path

# ── Config loading ────────────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "heartbeat.config.json")

def load_config():
    """Load config from heartbeat.config.json."""
    if not os.path.exists(CONFIG_FILE):
        print(f"ERROR: Config not found at {CONFIG_FILE}")
        print("Run ./install.sh to create it, or copy heartbeat.config.example.json")
        sys.exit(1)
    with open(CONFIG_FILE, "r") as f:
        return json.load(f)

CONFIG = load_config()

# Resolve paths from config
PROJECT_DIR = os.path.expanduser(CONFIG.get("project_dir", "."))
HEARTBEAT_FILE = os.path.join(PROJECT_DIR, CONFIG.get("heartbeat_file", "HEARTBEAT.md"))
STATE_FILE = os.path.join(PROJECT_DIR, CONFIG.get("state_file", "heartbeat_state.json"))
RUNS_LOG = os.path.join(PROJECT_DIR, CONFIG.get("runs_log", "heartbeat_runs.jsonl"))
RESULTS_LOG = os.path.join(PROJECT_DIR, CONFIG.get("results_log", "heartbeat_results.jsonl"))
TEMP_DIR = CONFIG.get("temp_dir", "/tmp/heartbeat")
PID_FILE = CONFIG.get("pid_file", "/tmp/heartbeat.pid")
PAUSE_FILE = os.path.expanduser(CONFIG.get("pause_file", "~/.heartbeat-pause"))

ACTIVE_HOURS = tuple(CONFIG.get("active_hours", [8, 22]))
MAX_TASKS_PER_RUN = CONFIG.get("max_tasks_per_run", 3)
DEFAULT_TARGET_SESSION = CONFIG.get("default_target_session", "")
STAGGER_SECS = CONFIG.get("stagger_secs", 2)

# ── Utilities ─────────────────────────────────────────────────────────

def now_ts():
    return datetime.now().astimezone().isoformat()

def now_epoch_ms():
    return int(time.time() * 1000)

def gen_run_id():
    return hashlib.md5(str(time.time()).encode()).hexdigest()[:8]

def log_run(entry):
    entry.setdefault("ts", now_ts())
    os.makedirs(os.path.dirname(RUNS_LOG), exist_ok=True)
    with open(RUNS_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")

def log_result(entry):
    entry.setdefault("ts", now_ts())
    os.makedirs(os.path.dirname(RESULTS_LOG), exist_ok=True)
    with open(RESULTS_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")

# ── PID lockfile ──────────────────────────────────────────────────────

def acquire_pid_lock():
    try:
        if os.path.exists(PID_FILE):
            with open(PID_FILE, "r") as f:
                old_pid = int(f.read().strip())
            try:
                os.kill(old_pid, 0)
                return False
            except OSError:
                pass
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True

def release_pid_lock():
    try:
        os.remove(PID_FILE)
    except OSError:
        pass

# ── Parse HEARTBEAT.md ────────────────────────────────────────────────

def parse_heartbeat(filepath):
    """Parse tasks from HEARTBEAT.md using pyyaml for the tasks: block."""
    import yaml

    try:
        with open(filepath, "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            content = f.read()
            fcntl.flock(f, fcntl.LOCK_UN)
    except FileNotFoundError:
        return []

    # Find tasks: block — from "tasks:" to next markdown heading or EOF
    tasks_match = re.search(r'^tasks:\s*\n((?:[\s\S]*?)(?=\n#|\Z))', content, re.MULTILINE)
    if not tasks_match:
        return []

    tasks_yaml = "tasks:\n" + tasks_match.group(1)
    try:
        parsed = yaml.safe_load(tasks_yaml)
        if not parsed or "tasks" not in parsed or not isinstance(parsed["tasks"], list):
            return []
    except yaml.YAMLError as e:
        log_run({"run_id": "parse-error", "skip_reason": "parse-error", "error": str(e)})
        return []

    # Validate and set defaults
    valid = []
    for i, task in enumerate(parsed["tasks"]):
        if not isinstance(task, dict):
            continue
        if not all(k in task for k in ("name", "interval", "prompt")):
            continue
        task.setdefault("action", "alert")
        task.setdefault("target_session", DEFAULT_TARGET_SESSION)
        task.setdefault("type", "llm")
        task.setdefault("enabled", True)
        valid.append(task)

    return valid

# ── Interval parsing ──────────────────────────────────────────────────

def parse_interval_ms(interval_str):
    match = re.match(r'^(\d+)(m|h|d)$', str(interval_str).strip().lower())
    if not match:
        return None
    value, unit = int(match.group(1)), match.group(2)
    return value * {"m": 60_000, "h": 3_600_000, "d": 86_400_000}[unit]

# ── State management ──────────────────────────────────────────────────

def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            state = json.load(f)
            fcntl.flock(f, fcntl.LOCK_UN)
            return state
    except (FileNotFoundError, json.JSONDecodeError):
        return {"tasks": {}, "total_runs": 0, "total_skips": 0}

def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        json.dump(state, f, indent=2)
        fcntl.flock(f, fcntl.LOCK_UN)
    os.rename(tmp, STATE_FILE)

# ── Task due checking ─────────────────────────────────────────────────

def is_task_due(task, state, force=False):
    if not task.get("enabled", True):
        return False

    expires = task.get("expires")
    if expires:
        try:
            if datetime.now() > datetime.strptime(expires, "%Y-%m-%d"):
                return False
        except ValueError:
            pass

    if force:
        return True

    interval_ms = parse_interval_ms(task["interval"])
    if interval_ms is None:
        return False

    last_run = state.get("tasks", {}).get(task["name"], {}).get("last_run", 0)
    return now_epoch_ms() - last_run >= interval_ms

# ── tmux helpers ──────────────────────────────────────────────────────

def tmux_has_session(name):
    return subprocess.run(["tmux", "has-session", "-t", name], capture_output=True).returncode == 0

def tmux_capture_pane(name, lines=5):
    r = subprocess.run(["tmux", "capture-pane", "-t", name, "-p", "-l", str(lines)], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""

def tmux_send(name, text):
    subprocess.run(["tmux", "send-keys", "-t", name, text, "Enter"], capture_output=True)

def list_alive_sessions():
    r = subprocess.run(["tmux", "ls"], capture_output=True, text=True)
    if r.returncode != 0:
        return []
    return [line.split(":")[0] for line in r.stdout.strip().split("\n") if ":" in line]

# ── Session readiness ─────────────────────────────────────────────────

def is_session_ready(name):
    if not tmux_has_session(name):
        return False, "session-dead"

    output = tmux_capture_pane(name, lines=5)
    stripped = output.strip()

    if stripped.endswith(("$", "%", "#")):
        return False, "claude-not-running"
    if "compacting" in output.lower():
        return False, "mid-compact"

    time.sleep(1)
    output2 = tmux_capture_pane(name, lines=5)
    if output != output2:
        return False, "actively-streaming"

    return True, "ready"

# ── Prompt delivery ───────────────────────────────────────────────────

def write_prompt_file(task):
    os.makedirs(TEMP_DIR, exist_ok=True)
    path = os.path.join(TEMP_DIR, f"{task['name']}.md")
    with open(path, "w") as f:
        f.write(f"HEARTBEAT TASK: {task['name']}\n")
        f.write(f"Action: {task['action']}\n")
        f.write("Standing orders apply. Do not modify CLAUDE.md, skills, or infrastructure.\n")
        if task["action"] == "alert":
            f.write("Report only. Do not modify any files. Use only Read, Glob, Grep.\n")
        f.write(f"\n{task['prompt']}\n")
        f.write(f"\nAfter completing, append your result as a JSON line to: {RESULTS_LOG}\n")
        f.write(f'Format: {{"ts": "...", "task": "{task["name"]}", "session": "<your session>", ')
        f.write(f'"action_taken": "{task["action"]}", "result": "<finding>", ')
        f.write(f'"alert_hash": "<md5 of result>", "duplicate": false, "discord_posted": true}}\n')
        f.write("\nIf nothing needs attention, just reply HEARTBEAT_OK and do nothing else.\n")
    return path

def deliver_to_session(task, session, dry_run=False):
    prompt_path = write_prompt_file(task)
    cmd = f"Read and execute the heartbeat task at {prompt_path}. Follow standing orders. If nothing needs attention, reply HEARTBEAT_OK."
    if dry_run:
        print(f"  [DRY-RUN] Would send to {session}: {cmd[:100]}...")
        return True
    tmux_send(session, cmd)
    return True

def run_system_task(task, dry_run=False):
    if dry_run:
        print(f"  [DRY-RUN] Would run system command: {task['prompt'][:80]}...")
        return False, ""
    try:
        r = subprocess.run(task["prompt"], shell=True, capture_output=True, text=True, timeout=30)
        output = r.stdout.strip()
        return bool(output), output
    except Exception as e:
        return True, f"System task error: {e}"

# ── Main logic ────────────────────────────────────────────────────────

def cmd_status():
    tasks = parse_heartbeat(HEARTBEAT_FILE)
    state = load_state()
    alive = list_alive_sessions()
    now = now_epoch_ms()

    print(f"=== Heartbeat Status ({now_ts()}) ===\n")
    print(f"Paused: {'YES' if os.path.exists(PAUSE_FILE) else 'no'}")
    print(f"Total runs: {state.get('total_runs', 0)}")
    print(f"Total skips: {state.get('total_skips', 0)}")
    print(f"Sessions alive: {', '.join(alive) if alive else 'NONE'}")
    print(f"Tasks registered: {len(tasks)}")
    print(f"Config: {CONFIG_FILE}")
    print()

    for task in tasks:
        ts = state.get("tasks", {}).get(task["name"], {})
        last_run = ts.get("last_run", 0)
        interval_ms = parse_interval_ms(task["interval"]) or 0
        next_due = last_run + interval_ms
        is_due = now >= next_due
        failures = ts.get("consecutive_failures", 0)
        enabled = task.get("enabled", True)

        status = "DISABLED" if not enabled else ("DUE NOW" if is_due else "waiting")
        last_str = "never" if last_run == 0 else datetime.fromtimestamp(last_run / 1000).strftime("%Y-%m-%d %H:%M")
        next_str = "NOW" if (is_due or last_run == 0) else datetime.fromtimestamp(next_due / 1000).strftime("%H:%M")

        print(f"  {task['name']}")
        print(f"    interval: {task['interval']} | action: {task.get('action', 'alert')} | type: {task.get('type', 'llm')}")
        print(f"    target: {task.get('target_session', DEFAULT_TARGET_SESSION)}")
        print(f"    last run: {last_str} | next: {next_str} | status: {status}")
        if failures > 0:
            print(f"    ⚠ consecutive failures: {failures}")
        print()

def cmd_run(dry_run=False, force=False):
    rid = gen_run_id()
    start = time.time()

    if not dry_run and not acquire_pid_lock():
        log_run({"run_id": rid, "skip_reason": "overlap-locked"})
        return

    try:
        # Kill switch
        if os.path.exists(PAUSE_FILE):
            log_run({"run_id": rid, "skip_reason": "paused"})
            state = load_state()
            state["total_skips"] = state.get("total_skips", 0) + 1
            save_state(state)
            if dry_run:
                print("[PAUSED] Kill switch active. Remove ~/.heartbeat-pause to resume.")
            return

        # Active hours
        hour = datetime.now().hour
        if not force and (hour < ACTIVE_HOURS[0] or hour >= ACTIVE_HOURS[1]):
            log_run({"run_id": rid, "skip_reason": "quiet-hours"})
            state = load_state()
            state["total_skips"] = state.get("total_skips", 0) + 1
            save_state(state)
            if dry_run:
                print(f"[QUIET HOURS] {hour}:00 outside {ACTIVE_HOURS[0]}:00-{ACTIVE_HOURS[1]}:00.")
            return

        # Parse + filter
        tasks = parse_heartbeat(HEARTBEAT_FILE)
        if not tasks:
            log_run({"run_id": rid, "skip_reason": "no-tasks"})
            if dry_run:
                print("[NO TASKS] HEARTBEAT.md has no valid tasks.")
            return

        state = load_state()
        due = [t for t in tasks if is_task_due(t, state, force=force)]

        if not due:
            log_run({"run_id": rid, "skip_reason": "no-tasks-due", "tasks_checked": len(tasks)})
            state["total_skips"] = state.get("total_skips", 0) + 1
            state["total_runs"] = state.get("total_runs", 0) + 1
            save_state(state)
            if dry_run:
                print(f"[NO TASKS DUE] {len(tasks)} checked, none due.")
            return

        # Wake-from-sleep cap
        wake_cap = len(due) > MAX_TASKS_PER_RUN
        if wake_cap:
            due.sort(key=lambda t: parse_interval_ms(t["interval"]) or float("inf"))
            due = due[:MAX_TASKS_PER_RUN]

        if dry_run:
            print(f"=== Heartbeat Dry Run ({now_ts()}) ===")
            print(f"Tasks due: {len(due)}" + (" (capped)" if wake_cap else ""))
            print()

        # Route
        alive = list_alive_sessions()
        routed = {}
        readiness_skips = {}

        for task in due:
            target = task.get("target_session", DEFAULT_TARGET_SESSION)

            # System tasks
            if task.get("type") == "system":
                if dry_run:
                    print(f"  [{task['name']}] SYSTEM")
                    run_system_task(task, dry_run=True)
                else:
                    needs_alert, output = run_system_task(task)
                    state.setdefault("tasks", {}).setdefault(task["name"], {})
                    state["tasks"][task["name"]]["last_run"] = now_epoch_ms()
                    if needs_alert:
                        log_result({"run_id": rid, "task": task["name"], "session": "system", "action_taken": "system-alert", "result": output})
                routed["system"] = routed.get("system", 0) + 1
                continue

            # LLM tasks — readiness check
            if target not in alive:
                if DEFAULT_TARGET_SESSION in alive:
                    readiness_skips[target] = "session-dead"
                    target = DEFAULT_TARGET_SESSION
                else:
                    readiness_skips[target] = "session-dead-no-fallback"
                    continue

            ready, reason = is_session_ready(target)
            if not ready:
                if not dry_run:
                    time.sleep(10)
                    ready, reason = is_session_ready(target)
                if not ready and target != DEFAULT_TARGET_SESSION and DEFAULT_TARGET_SESSION in alive:
                    readiness_skips[target] = reason
                    target = DEFAULT_TARGET_SESSION
                    ready, reason = is_session_ready(target)
                if not ready:
                    readiness_skips[target] = reason
                    continue

            # Deliver
            if dry_run:
                print(f"  [{task['name']}] → {target} (action: {task['action']})")
                deliver_to_session(task, target, dry_run=True)
                print()
            else:
                deliver_to_session(task, target)
                state.setdefault("tasks", {}).setdefault(task["name"], {})
                state["tasks"][task["name"]]["last_run"] = now_epoch_ms()
                state["tasks"][task["name"]]["dispatched"] = now_epoch_ms()

            routed[target] = routed.get(target, 0) + 1
            if not dry_run:
                time.sleep(STAGGER_SECS)

        # Log + save
        duration_ms = int((time.time() - start) * 1000)
        state["total_runs"] = state.get("total_runs", 0) + 1
        save_state(state)

        log_run({
            "run_id": rid, "skip_reason": None, "tasks_checked": len(tasks),
            "tasks_due": len(due), "tasks_due_names": [t["name"] for t in due],
            "routed_to": routed, "readiness_skips": readiness_skips,
            "wake_cap": wake_cap, "sessions_alive": len(alive),
            "duration_ms": duration_ms, "dry_run": dry_run,
        })

        if dry_run:
            print(f"\nDuration: {duration_ms}ms | Routed: {routed} | Skips: {readiness_skips}")

    finally:
        if not dry_run:
            release_pid_lock()

# ── CLI ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    args = sys.argv[1:]
    if "--status" in args:
        cmd_status()
    elif "--dry-run" in args:
        cmd_run(dry_run=True, force="--now" in args)
    elif "--now" in args:
        cmd_run(force=True)
    else:
        cmd_run()
