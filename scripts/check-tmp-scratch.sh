#!/usr/bin/env bash
# Flags code and docs that put clones, venvs, browser profiles or fixed scratch dirs under /tmp (ticket #131).
# /tmp is a tmpfs: its pages live in RAM and swap, and one agent session that leaves a 365 MB clone there per
# run filled it (25 GB) and stalled the workstation. Scratch belongs under $TMPDIR (the `tmpdir` module sets
# it to ~/.cache/tmp) or a plain `mktemp -d`, which honours it.
#
#   scripts/check-tmp-scratch.sh [FILE...]     default: every tracked file; exit 1 when a line is flagged
#
# A line that must stay (a test that stages /tmp on purpose, a doc quoting the rule) ends with `tmp-scratch: ok`.
# The tests under tests/ and modules/*/tests/ stage /tmp trees on purpose and are skipped, as is this script.
set -euo pipefail
cd "$(dirname "$0")/.."

# git clone ... /tmp/x | python -m venv /tmp/x, virtualenv /tmp/x, uv venv /tmp/x | --user-data-dir=/tmp/x
# | mktemp ... /tmp/x or -p /tmp (a fixed /tmp path instead of $TMPDIR); quoted paths and venv.create("/tmp/x") too
# | | npm/pip/uv cache or target dir under /tmp
# shellcheck disable=SC2016  # the pattern is a regex: `${` is literal text to grep
pattern='(git clone|git worktree add|venv|virtualenv|mktemp|--user-data-dir|--cache-dir|--target|--prefix)([^|;&#]*[ ="'"'"'(])?/tmp/[A-Za-z0-9._${]|mktemp[^|;&#]*(-p|--tmpdir=?) ?["'"'"']?/tmp["'"'"' )]?([ ]|$)'

if [ $# -gt 0 ]; then
  files=("$@")
else
  mapfile -t files < <(git ls-files | grep -Ev '(^|/)tests?/|^scripts/check-tmp-scratch\.sh$|\.(png|jpg|svg|ico|gz|zip|woff2?)$')
fi

status=0
for file in "${files[@]}"; do
  [ -f "$file" ] || continue
  if hits=$(grep -nE "$pattern" "$file" 2>/dev/null | grep -Ev 'tmp-scratch: ok[[:space:]]*$'); then
    while IFS= read -r line; do
      echo "$file:$line"
    done <<<"$hits"
    status=1
  fi
done
if [ "$status" -ne 0 ]; then
  echo "scratch under /tmp (a tmpfs in RAM and swap): use \$TMPDIR (~/.cache/tmp) or a plain mktemp -d; see AGENTS.md" >&2
fi
exit "$status"
