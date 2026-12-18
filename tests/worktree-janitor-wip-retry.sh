#!/usr/bin/env bash
# worktree-janitor: a wip send that failed is named and remembered (stima-api#13464).
# One edited, pushed worktree whose origin refuses refs/wip/*; each apply run is read for the
# kept line, the state record, the origin's push counter and the steps line's holders_trees.
# Real git repositories and a local bare "origin"; lsof and gh are stubs.
# TAP-style; set WJ_SCRIPT to test another copy of the janitor.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py  # the real runner reaps real VMs (stima-api#8631)

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"
failures=0
ok() { printf 'ok - %s\n' "$1"; }
nok() { printf 'not ok - %s\n' "$1"; failures=$((failures + 1)); }
check() { local name=$1; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else nok "$name"; fi; }
refute() { local name=$1; shift; if "$@" >/dev/null 2>&1; then nok "$name"; else ok "$name"; fi; }

T="$(cd "$(mktemp -d)" && pwd -P)"
[ -n "${WJ_KEEP_TMP:-}" ] || trap 'rm -rf "$T"' EXIT
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
G() { git -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

ORIGIN="$T/origin.git"; PRIMARY="$T/primary"
G init -q --bare "$ORIGIN" -b main
G clone -q "$ORIGIN" "$PRIMARY" 2>/dev/null
echo init > "$PRIMARY/README.md"
G -C "$PRIMARY" add README.md
G -C "$PRIMARY" commit -qm init
G -C "$PRIMARY" push -q origin main

# A branch with one commit of its own (never landed on main) in worktree $T/wt-<name>.
mkwt() { # <name> [push]
  G -C "$PRIMARY" worktree add -q -b "$1" "$T/wt-$1" main
  echo "$1" > "$T/wt-$1/$1.txt"
  G -C "$T/wt-$1" add "$1.txt"
  G -C "$T/wt-$1" commit -qm "work on $1"
  if [ "${2:-}" = push ]; then G -C "$T/wt-$1" push -q origin "$1"; fi
}
wip_of() { git --git-dir="$ORIGIN" for-each-ref --format='%(refname)' "refs/wip/macmini/wt-$1-*"; }

# ─── Stubs and env (as tests/worktree-janitor.sh) ─────────────────────────────

STUBS="$T/stubs"; mkdir -p "$STUBS"
LSOF_CWD_FILE="$T/lsof-cwd.txt"; LSOF_OPEN_FILE="$T/lsof-open.txt"; export LSOF_CWD_FILE LSOF_OPEN_FILE
lsof_default() { printf 'p1\nn/\n' > "$LSOF_CWD_FILE"; printf 'p1\nn/dev/null\n' > "$LSOF_OPEN_FILE"; }
lsof_default
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
cat > "$STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" -d cwd "*) cat "$LSOF_CWD_FILE" ;;
  *) cat "$LSOF_OPEN_FILE" ;;
esac
STUB
chmod +x "$STUBS"/*

export CC_WJ_ROOT="$T" CC_WJ_LOG="$T/wj.log" CC_WJ_STATE_DIR="$T/state"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_CLAUDE_SESSIONS="$T/claude-sessions" CC_WJ_CLAUDE_PROJECTS="$T/claude-projects"
export CC_WJ_CODEX_LOCKS="$T/no-codex-locks" CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite"
export CC_WJ_ARCHIVE_DIR="$T/no-archive"
unset CC_WJ_RECLAIM_PUSHED
export CC_WJ_LAUNCHAGENTS_DIRS="$T/no-launchagents"
wj() { PATH="$STUBS:$PATH" bash "$WJ" --repo "$PRIMARY" "$@" 2>&1; }
phys() { (cd -P "$1" 2>/dev/null && pwd); }
block() { awk -v w="wt-$2" '/^  WORKTREE/ { on = index($0, w) && substr($0, length($0) - length(w) + 1) == w } on' "$1"; }
has() { grep -q -- "$2" "$1"; }


mkdir -p "$ORIGIN/hooks"
mkwt uc                            # clean, never pushed: kept, but it pays the holders step every sweep

# ─── A failed wip send is remembered (stima-api#13464) ────────────────────────
# One edited, pushed worktree whose origin refuses refs/wip/*; the hook counts each push it sees.

mkwt wf push
echo edited >> "$T/wt-wf/wf.txt"
WFPATH="$(phys "$T/wt-wf")"; WIPFAIL="$T/state/wip-send-failed.tsv"; PUSHES="$T/wip-pushes"; : > "$PUSHES"
printf '#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/wip/*) echo x >> "%s"; echo "denied by https://user:s3cret@example.com/x?token=abc123 policy" >&2; exit 1 ;; esac; done\n' "$PUSHES" > "$ORIGIN/hooks/pre-receive"
chmod +x "$ORIGIN/hooks/pre-receive"
pushes() { wc -l < "$PUSHES" | tr -d ' '; }
htrees() { grep 'removal phase steps' "$CC_WJ_LOG" | tail -1 | sed -n 's/.* holders_trees=\([0-9]*\)$/\1/p'; }
wf_run() { wj --apply > "$T/wf-$1.txt"; }
set_epoch() { awk -F'\t' -v OFS='\t' -v e="$1" '{ $3 = e; print }' "$WIPFAIL" > "$WIPFAIL.new" && mv "$WIPFAIL.new" "$WIPFAIL"; }
wf_block() { awk '/^  WORKTREE/ { on = index($0, "wt-wf") } on' "$1"; }

wf_run 1; H1="$(htrees)"
check "setup: the holders step ran for the wip tree and the clean one" test "$H1" -ge 2
check "first failed send keeps the tree" test -d "$T/wt-wf"
check "the kept line names the failed step" has "$T/wf-1.txt" "WIP-SEND-FAILED $WFPATH: push"
check "the log carries it" has "$CC_WJ_LOG" "WIP-SEND-FAILED $WFPATH: push"
check "a refusal says so and gives git's first line" has "$T/wf-1.txt" 'push: refused: .*denied by'
refute "no URL credential or token reaches the line" grep -Eq 's3cret|abc123|user:' "$T/wf-1.txt"
check "the record holds path, HEAD, epoch, why" \
  bash -c 'awk -F"\t" -v p="$1" -v h="$2" "NF == 4 && \$1 == p && \$2 == h && \$3 ~ /^[0-9]+\$/ && \$4 ~ /^push/ { ok = 1 } END { exit !ok }" "$3"' _ "$WFPATH" "$(G -C "$T/wt-wf" rev-parse HEAD)" "$WIPFAIL"
check "one push was tried" test "$(pushes)" = 1

wf_run 2; H2="$(htrees)"
wf_block "$T/wf-2.txt" > "$T/wf-2.block"
check "second run keeps it and names the remembered failure" has "$T/wf-2.txt" 'wip send failed 0 h ago (push.*); retried after 24 h or a new commit'
check "second run makes no push" test "$(pushes)" = 1
check "second run keeps it as the dirty tree it is" has "$T/wf-2.block" 'classification: KEEP(unrebuildable='
check "second run does not reach the recheck holders step for it" test "$H2" = "$((H1 - 1))"
refute "second run prints no WIP-SEND-FAILED" has "$T/wf-2.txt" 'WIP-SEND-FAILED'
set_epoch "$(( $(date +%s) - 7300 ))"; wf_run 2b
check "the age is in whole hours" has "$T/wf-2b.txt" 'wip send failed 2 h ago'

echo more >> "$T/wt-wf/wf.txt"; G -C "$T/wt-wf" commit -qam "second commit"; G -C "$T/wt-wf" push -q origin wf; echo post >> "$T/wt-wf/wf.txt"
wf_run 3
check "a new commit tries the send again" test "$(pushes)" = 2
check "and the record is replaced by one for the new HEAD" \
  bash -c '[ "$(grep -c . "$1")" = 1 ] && cut -f2 "$1" | grep -qx "$2"' _ "$WIPFAIL" "$(G -C "$T/wt-wf" rev-parse HEAD)"

set_epoch "$(( $(date +%s) - 25 * 3600 ))"; wf_run 4
check "a record older than CC_WJ_WIP_RETRY_HOURS is tried again" test "$(pushes)" = 3
CC_WJ_WIP_RETRY_HOURS=0 wf_run 5
check "CC_WJ_WIP_RETRY_HOURS=0 turns the memory off" test "$(pushes)" = 4
CC_WJ_WIP_RETRY_HOURS=2 wf_run 5b
check "a shorter CC_WJ_WIP_RETRY_HOURS keeps a fresh record" test "$(pushes)" = 4
set_epoch "$(( $(date +%s) - 3 * 3600 ))"; CC_WJ_WIP_RETRY_HOURS=2 wf_run 5c
check "and a record past it is tried" test "$(pushes)" = 5
CC_WJ_WIP_RETRY_HOURS=abc bash "$WJ" --repo "$PRIMARY" > "$T/wf-bad.txt" 2>&1; bad_rc=$?
check "a malformed CC_WJ_WIP_RETRY_HOURS stops the run" bash -c '[ "$1" = 2 ] && grep -q "CC_WJ_WIP_RETRY_HOURS=abc is not a whole number" "$2"' _ "$bad_rc" "$T/wf-bad.txt"

printf 'not a row\n\t\t\n%s\tnothex\tx\n' "$WFPATH" > "$WIPFAIL"
wf_run 6
check "a malformed state file is no record: the send is tried" test "$(pushes)" = 6
check "and the tree is kept" test -d "$T/wt-wf"
check "and the file is rewritten as one valid row" bash -c '[ "$(grep -c . "$1")" = 1 ] && [ "$(awk -F"\t" "{ print NF }" "$1")" = 4 ]' _ "$WIPFAIL"

mv "$ORIGIN/hooks/pre-receive" "$T/pre-receive.off"
set_epoch "$(( $(date +%s) - 25 * 3600 ))"
wf_run 7
check "once origin accepts, the retry succeeds and removes the tree" test ! -d "$T/wt-wf"
check "the wip ref exists" test "$(wip_of wf | grep -c .)" = 1
check "the record is gone" bash -c '! grep -q "$2" "$1" 2>/dev/null' _ "$WIPFAIL" "$WFPATH"

echo
if [ "$failures" -eq 0 ]; then echo "worktree-janitor-wip-retry: all passed"; else echo "worktree-janitor-wip-retry: $failures failed"; fi
[ "$failures" -eq 0 ]
