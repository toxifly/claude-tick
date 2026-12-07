#!/bin/bash
# Link the tick command and skill into this machine's user directories, and pull updates
# once a day (fast-forward only: local changes or a diverged branch are left alone). The
# hourly entry checks the last fetch locally, so a machine that was off catches up.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
mkdir -p ~/.local/bin ~/.claude/skills
ln -sfn "$ROOT/tick.py" ~/.local/bin/tick
ln -sfn "$ROOT/skill/tick" ~/.claude/skills/tick
ln -sfn "$ROOT/review_gate.py" ~/.local/bin/review-gate
ln -sfn "$ROOT/skill/review-gate" ~/.claude/skills/review-gate
python3 - <<'PY'
import json, os, shutil
path = os.path.expanduser("~/.claude/settings.json")
cfg = json.load(open(path)) if os.path.exists(path) else {}
entry = {"matcher": "Bash", "hooks": [{"type": "command", "timeout": 15,
         "command": '"$HOME"/.local/bin/review-gate hook'}]}
ours = lambda e: any("review-gate hook" in h.get("command", "") for h in e.get("hooks", []))
hooks = cfg.setdefault("hooks", {})
before = json.dumps(hooks)
for event in ("PreToolUse", "PostToolUse"):  # Post hands the gate's notes to Claude
    entries = hooks.setdefault(event, [])
    if not any(ours(e) for e in entries):
        entries.append(entry)
if json.dumps(hooks) != before:
    if os.path.exists(path):
        shutil.copy(path, path + ".bak")
    json.dump(cfg, open(path, "w"), indent=2)
    print("updated the review-gate hook in", path)
PY
PULL="0 * * * * find '$ROOT/.git/FETCH_HEAD' -mmin -1440 2>/dev/null | grep -q . || git -C '$ROOT' pull -q --ff-only >/dev/null 2>&1 # claude-tick auto-update"
{ crontab -l 2>/dev/null | grep -v '# claude-tick auto-update' || true; echo "$PULL"; } | crontab -
echo "installed: tick, review-gate (command, skill, push hook) -> $ROOT; auto-pull daily"
