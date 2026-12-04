#!/bin/sh
# Preflight check for all `doc-*` skills:
# verifies `amy-docs` >= 0.1.0 is on PATH and runs `amy-docs doctor`.

set -eu

MIN_VERSION="0.1.0"

if ! command -v amy-docs >/dev/null 2>&1; then
  cat >&2 <<'EOF'
error: `amy-docs` CLI not found on PATH.

Install it via one of:
  uv tool install ./docs-cli
  pip install --no-deps -e ./docs-cli
  brew bundle && brew install databeets/tap/amy-docs
EOF
  exit 1
fi

RAW_VERSION=$(amy-docs --version 2>&1 || true)
ACTUAL_VERSION=$(printf '%s\n' "$RAW_VERSION" | awk '{ for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+\.[0-9]+\.[0-9]+/) { print $i; exit } }')

if [ -z "$ACTUAL_VERSION" ]; then
  printf 'error: unable to parse `amy-docs --version` output: %s\n' "$RAW_VERSION" >&2
  exit 1
fi

VERSION_OK=$(awk -v actual="$ACTUAL_VERSION" -v min="$MIN_VERSION" '
  BEGIN {
    split(actual, a, ".");
    split(min, m, ".");
    for (i = 1; i <= 3; i++) {
      av = int(a[i]);
      mv = int(m[i]);
      if (av > mv) { print 1; exit }
      if (av < mv) { print 0; exit }
    }
    print 1;
  }
')

if [ "$VERSION_OK" != "1" ]; then
  cat >&2 <<EOF
error: amy-docs $ACTUAL_VERSION is older than required $MIN_VERSION.

Upgrade with:
  uv tool install --force ./docs-cli
  pip install --no-deps -U ./docs-cli
EOF
  exit 1
fi

exec amy-docs doctor "$@"
