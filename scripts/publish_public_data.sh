#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 <tasas|banxico|salud|tarjetas> <new-file> [remote]" >&2
  exit 2
}

if [[ $# -lt 2 || $# -gt 3 ]]; then
  usage
fi

kind="$1"
new_file="$2"
remote="${3:-${PUBLIC_DATA_REMOTE:-}}"
branch="datos"
changes_target=""

case "$kind" in
  tasas)
    target="tasas.json"
    ;;
  banxico)
    target="banxico.json"
    ;;
  salud)
    target="salud.json"
    changes_target="cambios-salud.json"
    ;;
  tarjetas)
    target="tarjetas.json"
    changes_target="cambios-tarjetas.json"
    ;;
  *)
    echo "error: kind must be tasas, banxico, salud, or tarjetas" >&2
    exit 2
    ;;
esac

if [[ ! -f "$new_file" ]]; then
  echo "error: new public file not found: $new_file" >&2
  exit 1
fi

if [[ -n "${MBM_BIN:-}" ]]; then
  mbm_cmd=("$MBM_BIN")
elif command -v mbm >/dev/null 2>&1; then
  mbm_cmd=(mbm)
elif [[ -n "${PYTHON:-}" ]]; then
  mbm_cmd=("$PYTHON" -m mx_bank_monitor.cli)
elif command -v python >/dev/null 2>&1; then
  mbm_cmd=(python -m mx_bank_monitor.cli)
else
  echo "error: mbm command not found" >&2
  exit 1
fi

if [[ -n "${PYTHON:-}" ]]; then
  python_cmd=("$PYTHON")
elif command -v python3 >/dev/null 2>&1; then
  python_cmd=(python3)
elif command -v python >/dev/null 2>&1; then
  python_cmd=(python)
else
  python_cmd=()
fi

json_equal_except_generado() {
  local left="$1"
  local right="$2"
  if [[ ${#python_cmd[@]} -eq 0 ]]; then
    return 1
  fi
  "${python_cmd[@]}" - "$left" "$right" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    left = json.load(handle)
with open(sys.argv[2], encoding="utf-8") as handle:
    right = json.load(handle)
left.pop("generado", None)
right.pop("generado", None)
raise SystemExit(0 if left == right else 1)
PY
}

merge_health_changes() {
  local new_changes="$1"
  local existing_changes="$2"
  local output_changes="$3"
  if [[ ${#python_cmd[@]} -eq 0 ]]; then
    echo "error: python is required to merge salud change records" >&2
    exit 1
  fi
  "${python_cmd[@]}" - "$new_changes" "$existing_changes" "$output_changes" <<'PY'
import json
import os
import sys

new_path, old_path, out_path = sys.argv[1:]
with open(new_path, encoding="utf-8") as handle:
    new_records = json.load(handle)
if not isinstance(new_records, list):
    raise SystemExit("error: new health change records are not a list")
existing = []
if os.path.exists(old_path):
    with open(old_path, encoding="utf-8") as handle:
        existing = json.load(handle)
    if not isinstance(existing, list):
        raise SystemExit("error: cambios-salud.json on the branch is not a list")
records = (existing + new_records)[-500:]
with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
    json.dump(records, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
PY
}

if [[ -z "$remote" ]]; then
  server="${GITHUB_SERVER_URL:-https://github.com}"
  repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
  remote="${server}/${repo}.git"
fi

if [[ -n "${GITHUB_TOKEN:-}" && "$remote" == https://* ]]; then
  host="${remote#https://}"
  host="${host%%/*}"
  token_b64="$(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 | tr -d '\r\n')"
  if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
    echo "::add-mask::$token_b64"
  fi
  # Through the environment, so that the token is never a command argument.
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="http.https://${host}/.extraheader"
  export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic ${token_b64}"
fi

work_root="$(mktemp -d)"
trap 'rm -rf "$work_root"' EXIT
work="$work_root/repo"
check_changes="$work_root/new-cambios-salud.json"

if ! ls_output="$(git ls-remote --heads "$remote" "refs/heads/$branch")"; then
  echo "error: could not read branch $branch from $remote" >&2
  exit 1
fi

if [[ -n "$ls_output" ]]; then
  if ! git -c core.autocrlf=false clone --quiet \
    --branch "$branch" --single-branch "$remote" "$work"; then
    echo "error: could not clone branch $branch from $remote" >&2
    exit 1
  fi
else
  echo "branch $branch does not exist yet; creating it as an orphan branch"
  git init --quiet "$work"
  git -C "$work" symbolic-ref HEAD "refs/heads/$branch"
fi
git -C "$work" config core.autocrlf false

check_args=(check-public-data --kind "$kind" --new "$new_file")
if [[ "$kind" != "tasas" && "${ACCEPT_REVISIONS:-false}" == "true" ]]; then
  check_args+=(--accept-revisions)
fi
if [[ "$kind" == "salud" ]]; then
  check_args+=(--changes-output "$check_changes")
fi
if [[ -n "$ls_output" && -f "$work/$target" ]]; then
  check_args+=(--current "$work/$target")
fi
if ! "${mbm_cmd[@]}" "${check_args[@]}"; then
  echo "error: public data check failed; branch $branch was not changed" >&2
  exit 1
fi

if [[ "$kind" == "salud" && -n "$ls_output" && -f "$work/$target" ]]; then
  if json_equal_except_generado "$new_file" "$work/$target"; then
    echo "no change for $target in branch $branch"
    exit 0
  fi
fi

# The README lists every file, so it is written again when a kind is published for the first time.
write_readme=false
if [[ ! -f "$work/$target" ]]; then
  write_readme=true
fi

if [[ "$kind" == "tarjetas" ]]; then
  if ! "${mbm_cmd[@]}" apply-public-cards \
    --new "$new_file" \
    --target "$work/$target" \
    --history "$work/$changes_target"; then
    echo "error: public cards update failed; branch $branch was not changed" >&2
    exit 1
  fi
else
  cp "$new_file" "$work/$target"
fi
if [[ "$kind" == "salud" ]]; then
  merge_health_changes "$check_changes" "$work/$changes_target" "$work/$changes_target"
fi
if [[ "$write_readme" == "true" ]]; then
  cat > "$work/README.md" <<'EOF'
# Public data

This branch is generated by GitHub Actions from
`daardavid/mexican-banking-monitor`. It holds only:

- `tasas.json`: advertised savings rates published by the monitor.
- `banxico.json`: Banco de Mexico UDI, CETES 28 days, and annual inflation.
- `salud.json`: health of Mexican banks and SOFIPOs published by the monitor.
- `cambios-salud.json`: accepted corrections to `salud.json` (newest 500).
- `tarjetas.json`: Banco de Mexico credit card comparison.
- `cambios-tarjetas.json`: recent same-month corrections to `tarjetas.json`.

Do not edit these files by hand.
EOF
fi

commit_message="Publish $target"
if [[ "${PUBLIC_DATA_PUBLISHER:-}" == "laptop" ]]; then
  # The workflow's backup gate looks for this mark.
  commit_message="$commit_message (laptop)"
  git -C "$work" config user.name "mbm-laptop"
  git -C "$work" config user.email "mbm-laptop@localhost"
else
  git -C "$work" config user.name "github-actions[bot]"
  git -C "$work" config user.email "41898282+github-actions[bot]@users.noreply.github.com"
fi
git -C "$work" add -- "$target"
if [[ -n "$changes_target" && -f "$work/$changes_target" ]]; then
  git -C "$work" add -- "$changes_target"
fi
if [[ "$write_readme" == "true" ]]; then
  git -C "$work" add -- README.md
fi
if git -C "$work" diff --cached --quiet; then
  echo "no change for $target in branch $branch"
  exit 0
fi
git -C "$work" commit --quiet -m "$commit_message"

refspec="HEAD:refs/heads/$branch"
if git -C "$work" push --quiet "$remote" "$refspec"; then
  echo "published $target to $branch"
  exit 0
fi

echo "warning: push to $branch was rejected; fetching and retrying once" >&2
if [[ -n "$ls_output" ]]; then
  if ! git -C "$work" fetch --quiet "$remote" \
    "+refs/heads/$branch:refs/remotes/origin/$branch"; then
    echo "error: could not fetch branch $branch after rejected push" >&2
    exit 1
  fi
  if ! git -C "$work" rebase --quiet "refs/remotes/origin/$branch"; then
    git -C "$work" rebase --abort >/dev/null 2>&1 || true
    echo "error: could not rebase onto updated branch $branch" >&2
    exit 1
  fi
else
  if ! git -C "$work" fetch --quiet "$remote" \
    "+refs/heads/*:refs/remotes/origin/*"; then
    if [[ -n "$(git ls-remote --heads "$remote")" ]]; then
      echo "error: could not fetch $remote after rejected push" >&2
      exit 1
    fi
  fi
  if git -C "$work" rev-parse --verify --quiet "refs/remotes/origin/$branch" >/dev/null; then
    if ! git -C "$work" rebase --quiet "refs/remotes/origin/$branch"; then
      git -C "$work" rebase --abort >/dev/null 2>&1 || true
      echo "error: could not rebase onto updated branch $branch" >&2
      exit 1
    fi
  fi
fi
if ! git -C "$work" push --quiet "$remote" "$refspec"; then
  echo "error: push to $branch failed after retry" >&2
  exit 1
fi
echo "published $target to $branch"
