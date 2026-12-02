#!/bin/sh
# Install Amy Agent Skills into kaban-dispatcher (flat <skills_dir>/<name>.md)
# and/or interactive harness discovery directories (.agents/skills/<name>/SKILL.md).

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SRC_SKILLS_DIR="$REPO_ROOT/skills"

DISPATCHER_DIR=""
AGENTS_DIR=""
USE_SYMLINK=0

usage() {
  cat <<'EOF'
Usage: install-skills.sh [OPTIONS]

Install Amy skills from skills/<name>/SKILL.md into one or both target layouts:

Options:
  --dispatcher-dir DIR   Install flat <DIR>/<name>.md files for kaban-dispatcher
  --agents-dir DIR       Install nested <DIR>/<name>/SKILL.md for interactive harnesses
                         (for example: /path/to/org-brain/.agents/skills)
  --symlink              Create symlinks instead of copying files
  -h, --help             Show this help message

Examples:
  ./scripts/install-skills.sh --dispatcher-dir /path/to/dispatcher/skills
  ./scripts/install-skills.sh --symlink \
    --dispatcher-dir /path/to/dispatcher/skills \
    --agents-dir /path/to/org-brain/.agents/skills
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dispatcher-dir)
      if [ "$#" -lt 2 ]; then
        printf 'error: --dispatcher-dir requires a directory argument\n' >&2
        exit 2
      fi
      DISPATCHER_DIR=$2
      shift 2
      ;;
    --agents-dir)
      if [ "$#" -lt 2 ]; then
        printf 'error: --agents-dir requires a directory argument\n' >&2
        exit 2
      fi
      AGENTS_DIR=$2
      shift 2
      ;;
    --symlink)
      USE_SYMLINK=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'error: unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ -z "$DISPATCHER_DIR" ] && [ -z "$AGENTS_DIR" ]; then
  printf 'error: specify at least one of --dispatcher-dir or --agents-dir\n' >&2
  usage >&2
  exit 2
fi

if [ ! -d "$SRC_SKILLS_DIR" ]; then
  printf 'error: source skills directory not found: %s\n' "$SRC_SKILLS_DIR" >&2
  exit 1
fi

install_file() {
  src=$1
  dst=$2
  rm -f "$dst"
  if [ "$USE_SYMLINK" -eq 1 ]; then
    ln -s "$src" "$dst"
  else
    cp "$src" "$dst"
  fi
}

if [ -n "$DISPATCHER_DIR" ]; then
  mkdir -p "$DISPATCHER_DIR"
fi

if [ -n "$AGENTS_DIR" ]; then
  mkdir -p "$AGENTS_DIR"
fi

count=0
for skill_dir in "$SRC_SKILLS_DIR"/*; do
  [ -d "$skill_dir" ] || continue
  skill_file="$skill_dir/SKILL.md"
  [ -f "$skill_file" ] || continue
  skill_name=$(basename "$skill_dir")

  if [ -n "$DISPATCHER_DIR" ]; then
    install_file "$skill_file" "$DISPATCHER_DIR/$skill_name.md"
  fi

  if [ -n "$AGENTS_DIR" ]; then
    mkdir -p "$AGENTS_DIR/$skill_name"
    install_file "$skill_file" "$AGENTS_DIR/$skill_name/SKILL.md"
  fi

  count=$((count + 1))
done

if [ "$count" -eq 0 ]; then
  printf 'error: no skills found under %s\n' "$SRC_SKILLS_DIR" >&2
  exit 1
fi

mode="copied"
if [ "$USE_SYMLINK" -eq 1 ]; then
  mode="symlinked"
fi

if [ -n "$DISPATCHER_DIR" ]; then
  printf 'Installed (%s) %d skills -> %s/<name>.md\n' "$mode" "$count" "$DISPATCHER_DIR"
fi
if [ -n "$AGENTS_DIR" ]; then
  printf 'Installed (%s) %d skills -> %s/<name>/SKILL.md\n' "$mode" "$count" "$AGENTS_DIR"
fi
