#!/bin/sh
# Install Amy Agent Skills into the Model 2 unified skills directory
# (~/.config/databeets/skills/<name>/SKILL.md by default), kaban-dispatcher
# flat layout (<dir>/<name>.md), and/or interactive harness discovery directories.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
SRC_SKILLS_DIR="$REPO_ROOT/skills"

SKILLS_DIR=""
DISPATCHER_DIR=""
AGENTS_DIR=""
LINK_AGENTS=0
LINK_CLAUDE=0
USE_SYMLINK=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: install-skills.sh [OPTIONS]

Install Amy skills from skills/<name>/SKILL.md.
By default (when no directory flag is specified), installs nested
<name>/SKILL.md directories into ${XDG_CONFIG_HOME:-$HOME/.config}/databeets/skills.

Options:
  --skills-dir DIR       Install nested <DIR>/<name>/SKILL.md
                         (default: ${XDG_CONFIG_HOME:-$HOME/.config}/databeets/skills)
  --agents-dir DIR       Install nested <DIR>/<name>/SKILL.md (alias for --skills-dir)
  --dispatcher-dir DIR   Install flat <DIR>/<name>.md files for legacy kaban-dispatcher
  --link-agents          Symlink each installed skill dir into ~/.agents/skills/<name>
  --link-claude          Symlink each installed skill dir into ~/.claude/skills/<name>
  --symlink              Create symlinks instead of copying SKILL.md / .md files
  --dry-run              Print actions without modifying target directories
  -h, --help             Show this help message

Examples:
  ./scripts/install-skills.sh
  ./scripts/install-skills.sh --link-agents --link-claude
  ./scripts/install-skills.sh --symlink --skills-dir ~/.config/databeets/skills
  ./scripts/install-skills.sh --dispatcher-dir /path/to/dispatcher/skills
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --skills-dir)
      if [ "$#" -lt 2 ]; then
        printf 'error: --skills-dir requires a directory argument\n' >&2
        exit 2
      fi
      SKILLS_DIR=$2
      shift 2
      ;;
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
    --link-agents)
      LINK_AGENTS=1
      shift
      ;;
    --link-claude)
      LINK_CLAUDE=1
      shift
      ;;
    --symlink)
      USE_SYMLINK=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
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

if [ -z "$SKILLS_DIR" ] && [ -z "$DISPATCHER_DIR" ] && [ -z "$AGENTS_DIR" ]; then
  SKILLS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/databeets/skills"
fi

if [ ! -d "$SRC_SKILLS_DIR" ]; then
  printf 'error: source skills directory not found: %s\n' "$SRC_SKILLS_DIR" >&2
  exit 1
fi

resolve_abs_dir() {
  target_dir=$1
  if [ -d "$target_dir" ]; then
    CDPATH= cd -- "$target_dir" && pwd
    return 0
  fi
  case "$target_dir" in
    /*) printf '%s\n' "$target_dir" ;;
    *) printf '%s/%s\n' "$(pwd)" "$target_dir" ;;
  esac
}

install_file() {
  src=$1
  dst=$2
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$USE_SYMLINK" -eq 1 ]; then
      printf '[dry-run] ln -s %s -> %s\n' "$src" "$dst"
    else
      printf '[dry-run] cp %s -> %s\n' "$src" "$dst"
    fi
    return 0
  fi
  rm -f "$dst"
  if [ "$USE_SYMLINK" -eq 1 ]; then
    ln -s "$src" "$dst"
  else
    cp "$src" "$dst"
  fi
}

link_dir() {
  src_dir=$1
  dst_link=$2
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] ln -s %s -> %s\n' "$src_dir" "$dst_link"
    return 0
  fi
  if [ -L "$dst_link" ] || [ -f "$dst_link" ]; then
    rm -f "$dst_link"
  elif [ -e "$dst_link" ]; then
    printf 'error: cannot replace non-symlink directory %s\n' "$dst_link" >&2
    exit 1
  fi
  ln -s "$src_dir" "$dst_link"
}

if [ "$DRY_RUN" -eq 0 ]; then
  if [ -n "$SKILLS_DIR" ]; then
    mkdir -p "$SKILLS_DIR"
  fi
  if [ -n "$DISPATCHER_DIR" ]; then
    mkdir -p "$DISPATCHER_DIR"
  fi
  if [ -n "$AGENTS_DIR" ]; then
    mkdir -p "$AGENTS_DIR"
  fi
  if [ "$LINK_AGENTS" -eq 1 ]; then
    mkdir -p "$HOME/.agents/skills"
  fi
  if [ "$LINK_CLAUDE" -eq 1 ]; then
    mkdir -p "$HOME/.claude/skills"
  fi
fi

if [ -n "$SKILLS_DIR" ]; then
  LINK_SOURCE_DIR=$(resolve_abs_dir "$SKILLS_DIR")
elif [ -n "$AGENTS_DIR" ]; then
  LINK_SOURCE_DIR=$(resolve_abs_dir "$AGENTS_DIR")
else
  LINK_SOURCE_DIR="$SRC_SKILLS_DIR"
fi

count=0
for skill_dir in "$SRC_SKILLS_DIR"/*; do
  [ -d "$skill_dir" ] || continue
  skill_file="$skill_dir/SKILL.md"
  [ -f "$skill_file" ] || continue
  skill_name=$(basename "$skill_dir")

  if [ -n "$SKILLS_DIR" ]; then
    if [ "$DRY_RUN" -eq 0 ]; then
      mkdir -p "$SKILLS_DIR/$skill_name"
    fi
    install_file "$skill_file" "$SKILLS_DIR/$skill_name/SKILL.md"
  fi

  if [ -n "$DISPATCHER_DIR" ]; then
    install_file "$skill_file" "$DISPATCHER_DIR/$skill_name.md"
  fi

  if [ -n "$AGENTS_DIR" ]; then
    if [ "$DRY_RUN" -eq 0 ]; then
      mkdir -p "$AGENTS_DIR/$skill_name"
    fi
    install_file "$skill_file" "$AGENTS_DIR/$skill_name/SKILL.md"
  fi

  if [ "$LINK_AGENTS" -eq 1 ]; then
    link_dir "$LINK_SOURCE_DIR/$skill_name" "$HOME/.agents/skills/$skill_name"
  fi

  if [ "$LINK_CLAUDE" -eq 1 ]; then
    link_dir "$LINK_SOURCE_DIR/$skill_name" "$HOME/.claude/skills/$skill_name"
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
if [ "$DRY_RUN" -eq 1 ]; then
  mode="dry-run ($mode)"
fi

if [ -n "$SKILLS_DIR" ]; then
  printf 'Installed (%s) %d skills -> %s/<name>/SKILL.md\n' "$mode" "$count" "$SKILLS_DIR"
fi
if [ -n "$DISPATCHER_DIR" ]; then
  printf 'Installed (%s) %d skills -> %s/<name>.md\n' "$mode" "$count" "$DISPATCHER_DIR"
fi
if [ -n "$AGENTS_DIR" ]; then
  printf 'Installed (%s) %d skills -> %s/<name>/SKILL.md\n' "$mode" "$count" "$AGENTS_DIR"
fi
if [ "$LINK_AGENTS" -eq 1 ]; then
  link_mode="linked"
  if [ "$DRY_RUN" -eq 1 ]; then
    link_mode="dry-run ($link_mode)"
  fi
  printf 'Symlinked (%s) %d skills -> %s/.agents/skills/<name>\n' "$link_mode" "$count" "$HOME"
fi
if [ "$LINK_CLAUDE" -eq 1 ]; then
  link_mode="linked"
  if [ "$DRY_RUN" -eq 1 ]; then
    link_mode="dry-run ($link_mode)"
  fi
  printf 'Symlinked (%s) %d skills -> %s/.claude/skills/<name>\n' "$link_mode" "$count" "$HOME"
fi
