# claude-heartbeat

Proactive recurring checks for Claude Code sessions. A lightweight cron scheduler that wakes your Claude Code sessions to check on things — overdue tasks, missing stats, unprocessed files — without you having to remember.

Zero LLM tokens when nothing needs attention. Routes tasks to the right session. Takes action or alerts you.

## How it works

```
macOS crontab (every 30 min)
  → heartbeat.py (Python, zero tokens)
    → skip logic: paused? quiet hours? anything due?
    → if tasks due: check session readiness
    → write prompt to temp file
    → tmux send-keys to target session
    → session runs check, reports findings
```

**Idle cost: $0.00.** The Python gatekeeper exits before any LLM call if nothing is due.

## Quick start

```bash
git clone https://github.com/GranDiego1/claude-heartbeat.git
cd claude-heartbeat
chmod +x install.sh
./install.sh
```

The installer asks for your project directory, default tmux session name, and active hours. Then:

```bash
python3 heartbeat.py --status    # see registered tasks and state
python3 heartbeat.py --dry-run   # see what would happen
python3 heartbeat.py --now       # run all tasks immediately
```

## Define tasks

Edit `HEARTBEAT.md` in your project directory:

```markdown
# Heartbeat

tasks:

- name: overdue-tasks
  interval: 2h
  action: alert
  prompt: "Read TODO.md. Flag any task past its due date."

- name: clean-inbox
  interval: 4h
  action: do
  prompt: "Check inbox/ for unprocessed files. Summarize and file them."

- name: disk-space
  interval: 12h
  type: system
  prompt: "df -h / | awk 'NR==2{print $5}'"
```

### Task fields

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | yes | — | Unique identifier |
| `interval` | yes | — | How often: `30m`, `2h`, `24h`, `168h` |
| `prompt` | yes | — | What to check or do |
| `action` | no | `alert` | `alert` (report) or `do` (act autonomously) |
| `target_session` | no | config default | tmux session to route to |
| `type` | no | `llm` | `llm` (Claude) or `system` (shell command, no LLM) |
| `enabled` | no | `true` | Set `false` to pause a task |
| `expires` | no | — | Auto-disable after date: `2026-12-31` |

## Multi-session routing

If you run multiple Claude Code sessions in tmux, tasks can target specific sessions:

```markdown
- name: check-stats
  interval: 4h
  action: alert
  target_session: Claude-Social-Media
  prompt: "Check if any posts need stat logging."
```

The gatekeeper checks if the target session is alive and ready before sending. If it's dead or busy, falls back to the default session.

## Controls

| Command | What it does |
|---|---|
| `touch ~/.heartbeat-pause` | Pause all heartbeats instantly |
| `rm ~/.heartbeat-pause` | Resume |
| `python3 heartbeat.py --dry-run` | Preview without sending |
| `python3 heartbeat.py --now` | Run all tasks immediately |
| `python3 heartbeat.py --status` | Show state, next due times |
| Set `enabled: false` on a task | Pause one task |

## Logging

- `heartbeat_runs.jsonl` — every gatekeeper cycle (including skips)
- `heartbeat_results.jsonl` — every task result from sessions

```bash
# Why didn't it fire?
tail heartbeat_runs.jsonl | python3 -m json.tool

# What did a task find?
grep overdue-tasks heartbeat_results.jsonl | python3 -m json.tool
```

## Architecture

Built for Claude Code on macOS. Uses:
- **macOS crontab** for scheduling (survives restarts)
- **Python** for the gatekeeper (pyyaml parsing, JSON state, flock)
- **tmux** for session delivery (send-keys via temp files)
- **HEARTBEAT.md** for task definitions (plain markdown, editable anywhere)

Inspired by [OpenClaw's](https://github.com/openclaw/openclaw) heartbeat and cron systems.

## License

MIT
