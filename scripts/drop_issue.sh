#!/usr/bin/env bash
# Keep exactly one GitHub issue listing dropped savings products.
# Usage: drop_issue.sh <directory with drops.json and drops.md>
set -euo pipefail

dir="$1"
label="savings-rate-drop"
gh label create "$label" --color "B60205" --description "Advertised savings rates that stopped publishing" >/dev/null 2>&1 || true
gh issue list --label "$label" --state open --limit 20 --json number > "$dir/open-issues.json"
uv run --no-sync python - "$dir" <<'PY'
import json
import sys
from pathlib import Path

from mx_bank_monitor.domain.savings_rate_drops import (
    DROP_ISSUE_TITLE,
    decide_drop_issue_action,
    parse_drops_snapshot,
)

root = Path(sys.argv[1])
drops = parse_drops_snapshot(json.loads((root / "drops.json").read_text(encoding="utf-8")))
raw_issues = json.loads((root / "open-issues.json").read_text(encoding="utf-8"))
numbers = tuple(int(item["number"]) for item in raw_issues)
action = decide_drop_issue_action(open_issue_numbers=numbers, drop_count=len(drops))
number = str(numbers[0]) if numbers else ""
(root / "issue-action.txt").write_bytes(f"{action}\n{number}\n{DROP_ISSUE_TITLE}\n".encode())
PY
{ read -r action; read -r number; read -r title; } < "$dir/issue-action.txt"
case "$action" in
  create)
    gh issue create --title "$title" --body-file "$dir/drops.md" --label "$label"
    ;;
  edit)
    gh issue view "$number" --json body > "$dir/existing-issue.json"
    if uv run --no-sync python -c "import json, pathlib, sys; root = pathlib.Path(sys.argv[1]); old = json.loads((root / 'existing-issue.json').read_text(encoding='utf-8'))['body']; new = (root / 'drops.md').read_text(encoding='utf-8'); raise SystemExit(0 if old.strip() == new.strip() else 1)" "$dir"; then
      echo "drop issue body unchanged"
    else
      gh issue edit "$number" --body-file "$dir/drops.md"
    fi
    ;;
  close)
    gh issue close "$number"
    ;;
  none)
    echo "no drop issue change"
    ;;
  *)
    echo "error: unexpected drop issue action" >&2
    exit 1
    ;;
esac
