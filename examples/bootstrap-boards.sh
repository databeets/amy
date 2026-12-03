#!/bin/sh
# Bootstrap the six Personal & Work/Context Factory boards on a running Kaban server.
#
# Environment variables:
#   KABAN_URL    Kaban server URL (default: http://127.0.0.1:4180)
#   KABAN_ACTOR  Acting owner identity (default: owner)

set -eu

KABAN_URL=${KABAN_URL:-http://127.0.0.1:4180}
KABAN_ACTOR=${KABAN_ACTOR:-owner}
export KABAN_URL KABAN_ACTOR

if ! command -v kaban >/dev/null 2>&1; then
  printf 'error: kaban CLI not found on PATH\n' >&2
  exit 1
fi

create_board() {
  key=$1
  name=$2
  printf 'Creating board %s (%s) on %s...\n' "$key" "$name" "$KABAN_URL"
  if kaban board create "$key" "$name" --example "$key" --actor "$KABAN_ACTOR"; then
    return 0
  else
    status=$?
    if [ "$status" -eq 5 ]; then
      printf '  -> board %s already exists (skipping)\n' "$key"
      return 0
    fi
    return "$status"
  fi
}

create_board personal "Personal Work"
create_board amy "Amy Chief of Staff"
create_board reviews "Design & PR Reviews"
create_board writing "Technical Writing & ADRs"
create_board incidents "Incident Synthesis & Audits"
create_board projects "Projects & Milestones"

printf 'Done. Verify with: kaban board list\n'
