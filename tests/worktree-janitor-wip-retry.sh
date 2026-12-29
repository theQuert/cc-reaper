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
printf '#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/wip/*) echo x >> "%s"; echo "denied by https://user:s3cret@example.com/x?token=abc123 policy Authorization: Bearer zzbearer99 ghu_AAAAAA1111 ghr_BBBBBB2222" >&2; exit 1 ;; esac; done\n' "$PUSHES" > "$ORIGIN/hooks/pre-receive"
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
refute "nor an Authorization token or a ghu_/ghr_ token" grep -Eq 'zzbearer99|ghu_AAAAAA|ghr_BBBBBB' "$T/wf-1.txt"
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

# ─── The abandon rule never frees a tree whose send is only being remembered ──
# Before the memory this tree was REMOVABLE(wip-pushed) and so never asked of abandon-archive; as a
# remembered failure it must stay out of the judge too, in shadow and in auto mode.
mv "$T/pre-receive.off" "$ORIGIN/hooks/pre-receive"
OLDSTAMP="$(python3 -c 'import time; print(time.strftime("%Y%m%d%H%M", time.localtime(time.time() - 864000)))')"
OLDWHEN="@$(python3 -c 'import time; print(int(time.time() - 864000))') +0000"
G -C "$PRIMARY" worktree add -q -b wa "$T/wt-wa" main
echo wa > "$T/wt-wa/wa.txt"; G -C "$T/wt-wa" add wa.txt
GIT_AUTHOR_DATE="$OLDWHEN" GIT_COMMITTER_DATE="$OLDWHEN" G -C "$T/wt-wa" commit -qm "work on wa"
G -C "$T/wt-wa" push -q origin wa; echo edited >> "$T/wt-wa/wa.txt"
find "$T/wt-wa" "$(git -C "$T/wt-wa" rev-parse --absolute-git-dir)" -exec touch -h -t "$OLDSTAMP" {} +
WAPATH="$(phys "$T/wt-wa")"
ab_run() { rm -f "${T:?}/state/abandon-pass"; PATH="$STUBS:$PATH" CC_WJ_ABANDON_DAYS=7 CC_WJ_ARCHIVE_DIR="$T/archive" "$@"; }
P0="$(pushes)"
ab_run wj --apply > "$T/wa-1.txt"
check "abandon: the first run sends once and keeps the old tree" bash -c '[ "$(wc -l < "$1" | tr -d " ")" = "$2" ] && [ -d "$3" ]' _ "$PUSHES" "$((P0 + 1))" "$T/wt-wa"
ab_run wj --apply > "$T/wa-2.txt"
check "abandon, shadow: run 2 keeps it, remembered" bash -c '[ -d "$1" ] && grep -q "wip send failed" "$2"' _ "$T/wt-wa" "$T/wa-2.txt"
refute "abandon, shadow: no WOULD-ARCHIVE-RECLAIM line for it" grep -q "WOULD-ARCHIVE-RECLAIM.*wt-wa" "$T/wa-2.txt" "$CC_WJ_LOG"

# An epoch with a leading zero that holds an 8 or 9 is octal to $(( )): it is no record.
awk -F'\t' -v OFS='\t' '{ $3 = "09"; print }' "$WIPFAIL" > "$WIPFAIL.new" && mv "$WIPFAIL.new" "$WIPFAIL"
P1="$(pushes)"
ab_run wj --apply > "$T/wa-3.txt"; wa3_rc=$?
check "octal epoch: the run finishes and prints no base error" bash -c '[ "$1" = 0 ] && ! grep -q "value too great" "$2" && grep -q "^Summary" "$2"' _ "$wa3_rc" "$T/wa-3.txt"
check "octal epoch: the send is tried again" test "$(pushes)" = "$((P1 + 1))"
check "octal epoch: the row is replaced by a canonical one" \
  bash -c 'awk -F"\t" -v p="$2" "\$1 == p && \$3 ~ /^[1-9][0-9]*\$/ { ok = 1 } END { exit !ok }" "$1"' _ "$WIPFAIL" "$WAPATH"

ab_run env CC_WJ_PROMOTED_RULES=abandon-archive PATH="$STUBS:$PATH" bash "$WJ" --repo "$PRIMARY" --apply > "$T/wa-4.txt" 2>&1
ab_run env CC_WJ_PROMOTED_RULES=abandon-archive PATH="$STUBS:$PATH" bash "$WJ" --repo "$PRIMARY" --apply > "$T/wa-5.txt" 2>&1
check "abandon, auto: the tree is still there after two runs" test -d "$T/wt-wa"
refute "abandon, auto: never REMOVABLE(abandoned) nor archived, then removed" grep -Eq 'REMOVABLE\(abandoned\)|archived, then removed' "$T/wa-4.txt" "$T/wa-5.txt"
check "abandon, auto: the run said why it kept it" has "$T/wa-5.txt" 'wip send failed'
refute "abandon, auto: no archive was written" bash -c '[ -n "$(find "$1" -mindepth 1 2>/dev/null | head -1)" ]' _ "$T/archive"

# ─── Disk pressure and a tree with edits (stima-api#16129) ────────────────────
# Pressure shortens the wait of finished trees. A tree somebody is editing keeps the configured one:
# a snapshot on origin is a backup, not the place its session works in.

rm -f "${ORIGIN:?}/hooks/pre-receive"   # origin takes refs/wip again
pressed() { CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_IDLE_HOURS=24 wj --apply > "$T/pressed.txt"; }
hours_old() { # <name> <hours>
  local stamp
  stamp="$(date -v-"$2"H '+%Y%m%d%H%M.%S' 2>/dev/null || date -d "$2 hours ago" '+%Y%m%d%H%M.%S')"
  find "$T/wt-$1" "$(git -C "$T/wt-$1" rev-parse --absolute-git-dir)" -exec touch -h -t "$stamp" {} +
}
mkwt pe push; echo edited >> "$T/wt-pe/pe.txt"
mkwt pn push; echo notes > "$T/wt-pn/notes.txt"
mkwt po push; echo edited >> "$T/wt-po/po.txt"
mkwt pc push
G -C "$PRIMARY" worktree add -q -b pl "$T/wt-pl" main; echo edited >> "$T/wt-pl/README.md"
for n in pe pn pc pl; do hours_old "$n" 3; done
hours_old po 30
pressed
check "pressure: the run is under pressure" has "$T/pressed.txt" 'disk pressure'
check "pressure: a pushed tree with tracked edits 3 h old is kept" test -d "$T/wt-pe"
check "pressure: so is one with an untracked file" test -d "$T/wt-pn"
check "pressure: so is one whose commit is on main" test -d "$T/wt-pl"
check "pressure: none of them was sent to refs/wip" test -z "$(wip_of pe)$(wip_of pn)$(wip_of pl)"
check "pressure: a clean pushed tree 3 h old still goes" test ! -d "$T/wt-pc"
check "pressure: an edited tree past the configured window still goes" test ! -d "$T/wt-po"
check "pressure: after its snapshot reached origin" test "$(wip_of po | grep -c .)" = 1

echo
if [ "$failures" -eq 0 ]; then echo "worktree-janitor-wip-retry: all passed"; else echo "worktree-janitor-wip-retry: $failures failed"; fi
[ "$failures" -eq 0 ]
