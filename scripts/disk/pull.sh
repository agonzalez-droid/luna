#!/usr/bin/env bash
# Runs INSIDE WSL. Copies the agent repos to the Windows Projects folder, skipping venvs and caches.
set -u
DEST=/mnt/c/Users/agonz/Projects
LOG=$DEST/luna/data/logs/pull_wsl.log
echo "---- pull.sh $(date)" >> "$LOG"
for r in "$HOME/projects/Finance-agents" "$HOME/personal-agent"; do
  [ -d "$r" ] || { echo "missing $r" >> "$LOG"; continue; }
  name=$(basename "$r")
  echo "copying $r -> $DEST/$name" >> "$LOG"
  mkdir -p "$DEST/$name"
  (cd "$r" && tar --exclude='.venv' --exclude='venv' --exclude='node_modules' --exclude='__pycache__' --exclude='.pytest_cache' --exclude='*.pyc' -cf - .) | (cd "$DEST/$name" && tar -xf -) 2>> "$LOG"
  echo "  files: $(find "$DEST/$name" -type f | wc -l)" >> "$LOG"
done
# also grab the git log + tree listing so history is readable even if .git copying had issues
for r in "$HOME/projects/Finance-agents" "$HOME/personal-agent"; do
  [ -d "$r/.git" ] && (cd "$r" && echo "== git log $(basename $r)" && git log --oneline -30) >> "$LOG" 2>&1
done
echo "---- pull.sh done" >> "$LOG"
