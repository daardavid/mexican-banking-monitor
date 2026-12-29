#!/usr/bin/env bash
# Daily savings-rate reading on the owner's computer (docs/operations/savings-rates.md).
# Runs only inside a dedicated runner folder: <home>/repo, <home>/state, <home>/logs.
# The whole body is a function so that updating the clone cannot change a running script.
set -euo pipefail

main() {
  local repo home name log
  repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  home="$(dirname "$repo")"
  if [[ ! -f "$home/.mbm-runner" ]]; then
    echo "error: $home is not a runner folder; refusing to reset this copy" >&2
    exit 1
  fi
  name="daardavid/mexican-banking-monitor"
  mkdir -p "$home/logs" "$home/state"
  log="$home/logs/savings-rates-$(date +%F).log"
  exec >> "$log" 2>&1
  echo "=== start $(date '+%F %T') ==="
  trap 'echo "=== exit $? $(date "+%F %T") ==="' EXIT

  export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never NO_COLOR=1 PYTHONUTF8=1
  cd "$repo"
  git fetch --quiet origin main
  git checkout --quiet --force --detach FETCH_HEAD
  echo "code: $(git log --oneline -1)"
  uv sync --locked --no-dev --quiet

  local run="$home/run"
  rm -rf "$run"
  mkdir -p "$run"

  local args=(--output "$run/rates.json" --state "$run/state.json" --reading "$run/reading.json")
  if [[ -f "$home/state/state.json" ]]; then
    args+=(--previous-state "$home/state/state.json")
  fi
  uv run --no-sync mbm read-savings-rates "${args[@]}"

  local drops=(--current-reading "$run/reading.json" --output "$run/drops.md" --drops "$run/drops.json")
  if [[ -f "$home/state/reading.json" ]]; then
    drops+=(--previous-reading "$home/state/reading.json")
  elif [[ -f "$home/state/rates.json" ]]; then
    drops+=(--previous-rates "$home/state/rates.json")
  fi
  if [[ -f "$home/state/drops.json" ]]; then
    cp "$home/state/drops.json" "$run/drops.json"
    drops+=(--previous-drops "$home/state/drops.json")
  fi
  # The report must never stop publication.
  uv run --no-sync mbm report-savings-rate-drops "${drops[@]}" || echo "warning: drop report failed"

  uv run --no-sync mbm export-public-rates --rates "$run/rates.json" --output "$run/tasas.json"
  local file
  for file in state.json reading.json rates.json drops.json; do
    if [[ -f "$run/$file" ]]; then
      cp "$run/$file" "$home/state/$file"
    fi
  done

  local token
  token="$(gh auth token --user daardavid)"
  GITHUB_TOKEN="$token" GITHUB_REPOSITORY="$name" PUBLIC_DATA_PUBLISHER=laptop \
    PYTHON="$repo/.venv/Scripts/python.exe" \
    uv run --no-sync bash scripts/publish_public_data.sh tasas "$run/tasas.json"

  if [[ -f "$run/drops.md" ]]; then
    GH_TOKEN="$token" GH_REPO="$name" bash scripts/drop_issue.sh "$run" ||
      echo "warning: drop issue was not updated"
  fi
  find "$home/logs" -name 'savings-rates-*.log' -mtime +30 -delete
}

# Up to three attempts, ten minutes apart. The hidden console host of the task does not
# report exit codes, so Task Scheduler cannot retry by itself.
retry() {
  local attempt
  for attempt in 1 2 3; do
    if bash "${BASH_SOURCE[0]}" --once; then
      return 0
    fi
    if [[ "$attempt" -lt 3 ]]; then
      sleep 600
    fi
  done
  return 1
}

if [[ "${1:-}" == "--once" ]]; then
  main
else
  retry
fi
exit
