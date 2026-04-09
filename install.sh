#!/bin/bash
# install.sh — Set up claude-heartbeat interactively.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG_FILE="$SCRIPT_DIR/heartbeat.config.json"

echo ""
echo "  claude-heartbeat setup"
echo ""

# Project directory
read -rp "Where is your Claude Code project? " PROJECT_DIR
PROJECT_DIR=$(eval echo "$PROJECT_DIR")  # expand ~

if [[ ! -d "$PROJECT_DIR" ]]; then
  echo "Directory not found: $PROJECT_DIR"
  exit 1
fi

# Default target session
echo ""
echo "Which tmux session should run heartbeat tasks by default?"
echo "(This is your main Claude Code session name in tmux)"
read -rp "Session name: " DEFAULT_SESSION

# Active hours
echo ""
read -rp "Active hours start (0-23, default 8): " HOUR_START
HOUR_START=${HOUR_START:-8}
read -rp "Active hours end (0-23, default 22): " HOUR_END
HOUR_END=${HOUR_END:-22}

# Create config
cat > "$CONFIG_FILE" <<EOF
{
  "project_dir": "$PROJECT_DIR",
  "heartbeat_file": "HEARTBEAT.md",
  "state_file": "heartbeat_state.json",
  "runs_log": "heartbeat_runs.jsonl",
  "results_log": "heartbeat_results.jsonl",
  "temp_dir": "/tmp/heartbeat",
  "pid_file": "/tmp/heartbeat.pid",
  "pause_file": "~/.heartbeat-pause",
  "active_hours": [$HOUR_START, $HOUR_END],
  "max_tasks_per_run": 3,
  "default_target_session": "$DEFAULT_SESSION",
  "stagger_secs": 2
}
EOF

echo ""
echo "Config saved to $CONFIG_FILE"

# Create HEARTBEAT.md if not exists
HB_FILE="$PROJECT_DIR/HEARTBEAT.md"
if [[ ! -f "$HB_FILE" ]]; then
  cp "$SCRIPT_DIR/HEARTBEAT.md.example" "$HB_FILE"
  echo "Created $HB_FILE (from example)"
else
  echo "HEARTBEAT.md already exists at $HB_FILE"
fi

# Create empty state
STATE_FILE="$PROJECT_DIR/heartbeat_state.json"
if [[ ! -f "$STATE_FILE" ]]; then
  echo '{"tasks": {}, "total_runs": 0, "total_skips": 0}' > "$STATE_FILE"
  echo "Created $STATE_FILE"
fi

# Crontab
echo ""
echo "Install crontab entry? (runs every 30 minutes during active hours)"
read -rp "[y/N]: " INSTALL_CRON

if [[ "$INSTALL_CRON" =~ ^[Yy]$ ]]; then
  CRON_ENTRY="*/30 * * * * /usr/bin/python3 $SCRIPT_DIR/heartbeat.py >> /tmp/heartbeat-cron.log 2>&1"
  (crontab -l 2>/dev/null | grep -v "heartbeat.py"; echo "$CRON_ENTRY") | crontab -
  echo "Crontab installed: $CRON_ENTRY"
else
  echo "Skipped. Add manually:"
  echo "  */30 * * * * /usr/bin/python3 $SCRIPT_DIR/heartbeat.py"
fi

echo ""
echo "Done! Test with:"
echo "  python3 $SCRIPT_DIR/heartbeat.py --status"
echo "  python3 $SCRIPT_DIR/heartbeat.py --dry-run"
echo ""
echo "Kill switch:  touch ~/.heartbeat-pause"
echo "Resume:       rm ~/.heartbeat-pause"
echo ""
