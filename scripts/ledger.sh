#!/usr/bin/env bash
# Loads / saves the ledger (data/ + config/snapshot.json) for every workflow.
#   bash scripts/ledger.sh load
#   bash scripts/ledger.sh save "message"
#   bash scripts/ledger.sh to-branch      (used by the migrate_ledger workflow)
#   bash scripts/ledger.sh to-main        (used by the migrate_ledger workflow)
#
# Where the ledger lives is decided by the file config/ledger_mode on the main branch:
#   missing or "main"  -> the ledger is committed to main (exactly how it works today)
#   "branch"           -> the ledger lives on the branch "ledger", which always holds ONE
#                         commit (force-pushed), so the repository stops growing. The
#                         database is stored gzip-compressed there (about 4x smaller), which
#                         keeps it far below GitHub's 100 MB-per-file limit for years.
set -u
BR="ledger"
MODE="main"
if [ -f config/ledger_mode ]; then MODE="$(tr -d '[:space:]' < config/ledger_mode)"; fi
[ "$MODE" = "branch" ] || MODE="main"

ident() { git config user.name "content-network-bot"; git config user.email "bot@users.noreply.github.com"; }

load_branch() {
  if ! git ls-remote --exit-code --heads origin "$BR" >/dev/null 2>&1; then
    echo "ledger branch '$BR' does not exist - using the ledger on main"; return 0
  fi
  git fetch --quiet --depth=1 origin "$BR" || { echo "could not fetch the ledger branch"; return 1; }
  if ! git cat-file -e FETCH_HEAD:data/state.db.gz 2>/dev/null && ! git cat-file -e FETCH_HEAD:data/state.db 2>/dev/null; then
    echo "ledger branch has no database - using the ledger on main"; return 0
  fi
  rm -rf data
  git restore --source=FETCH_HEAD --worktree -- data
  if [ -f data/state.db.gz ]; then
    gunzip -c data/state.db.gz > data/state.db && rm -f data/state.db.gz
  fi
  mkdir -p config
  git restore --source=FETCH_HEAD --worktree -- config/snapshot.json 2>/dev/null || true
  echo "ledger loaded from branch '$BR'"
}

save_main() {
  ident
  git add data/ config/ 2>/dev/null
  if git diff --staged --quiet; then echo "no ledger changes"; return 0; fi
  git commit -q -m "$1"
  for i in 1 2 3; do
    git pull --rebase --autostash && git push && return 0
    sleep 10
  done
  echo "could not push the ledger to main"; return 1
}

save_branch() {
  ident
  local idx gz blob; idx="$(mktemp -u)"; gz="$(mktemp)"
  GIT_INDEX_FILE="$idx" git add -f data >/dev/null 2>&1
  if [ -f data/state.db ]; then
    gzip -n -6 -c data/state.db > "$gz"
    blob="$(git hash-object -w "$gz")"
    GIT_INDEX_FILE="$idx" git rm -q --cached --ignore-unmatch data/state.db >/dev/null 2>&1
    GIT_INDEX_FILE="$idx" git update-index --add --cacheinfo "100644,$blob,data/state.db.gz"
  fi
  rm -f "$gz"
  [ -f config/snapshot.json ] && GIT_INDEX_FILE="$idx" git add -f config/snapshot.json >/dev/null 2>&1
  local tree commit
  tree="$(GIT_INDEX_FILE="$idx" git write-tree)" || return 1
  rm -f "$idx"
  commit="$(git commit-tree "$tree" -m "$1")" || return 1
  for i in 1 2 3; do
    git push --force origin "$commit:refs/heads/$BR" && { echo "ledger saved to branch '$BR'"; return 0; }
    sleep 10
  done
  echo "could not push the ledger branch"; return 1
}

case "${1:-}" in
  load)
    [ "$MODE" = "branch" ] && load_branch || echo "ledger mode: main (nothing to load)" ;;
  save)
    msg="${2:-state}"
    if [ "$MODE" = "branch" ]; then save_branch "$msg"; else save_main "$msg"; fi ;;
  to-branch)
    save_branch "ledger: migrated from main" || exit 1
    ident; mkdir -p config; echo "branch" > config/ledger_mode
    git add config/ledger_mode
    git commit -q -m "ledger now lives on branch '$BR'"
    for i in 1 2 3; do git pull --rebase --autostash && git push && exit 0; sleep 10; done
    exit 1 ;;
  to-main)
    MODE=branch; load_branch || exit 1
    ident; mkdir -p config; echo "main" > config/ledger_mode
    git add -f data config/ledger_mode config/snapshot.json 2>/dev/null
    git commit -q -m "ledger moved back to main"
    for i in 1 2 3; do git pull --rebase --autostash && git push && exit 0; sleep 10; done
    exit 1 ;;
  *) echo "usage: ledger.sh load|save <msg>|to-branch|to-main"; exit 2 ;;
esac
