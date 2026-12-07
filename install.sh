#!/bin/bash
# Link the tick command and skill into this machine's user directories, and pull updates
# every 30 minutes (fast-forward only: local changes or a diverged branch are left alone).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
mkdir -p ~/.local/bin ~/.claude/skills
ln -sfn "$ROOT/tick.py" ~/.local/bin/tick
ln -sfn "$ROOT/skill/tick" ~/.claude/skills/tick
PULL="*/30 * * * * git -C '$ROOT' pull -q --ff-only >/dev/null 2>&1 # claude-tick auto-update"
{ crontab -l 2>/dev/null | grep -v '# claude-tick auto-update' || true; echo "$PULL"; } | crontab -
echo "installed: ~/.local/bin/tick, ~/.claude/skills/tick -> $ROOT; auto-pull every 30 min"
