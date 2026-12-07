#!/bin/bash
# Link the tick command and skill into this machine's user directories.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
mkdir -p ~/.local/bin ~/.claude/skills
ln -sfn "$ROOT/tick.py" ~/.local/bin/tick
ln -sfn "$ROOT/skill/tick" ~/.claude/skills/tick
echo "installed: ~/.local/bin/tick, ~/.claude/skills/tick -> $ROOT"
