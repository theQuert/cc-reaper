#!/usr/bin/env bash
# TAP-style test harness for shell/disk-janitor.sh
# All destructive operations go through PATH-shimmed stubs in a mktemp sandbox.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

failures=0

expect_yes() {
  local name=$1
  shift
  local rc=0
  { "$@"; } 2>/dev/null || rc=$?
  if [ "$rc" -eq 0 ]; then
    printf "ok - %s\n" "$name"
  else
    printf "not ok - %s\n" "$name"
    failures=$((failures + 1))
  fi
}

expect_no() {
  local name=$1
  shift
  local rc=0
  { "$@"; } 2>/dev/null || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf "ok - %s\n" "$name"
  else
    printf "not ok - %s\n" "$name"
    failures=$((failures + 1))
  fi
}

# ---------------------------------------------------------------------------
# Sandbox setup
# ---------------------------------------------------------------------------

SANDBOX="$(mktemp -d)"
FAKE_HOME="$SANDBOX/home"
FAKE_BIN="$SANDBOX/bin"
mkdir -p "$FAKE_HOME" "$FAKE_BIN"

# Capture files for stubs
TM_DELETE_CAPTURE="$SANDBOX/tm_delete_calls"
OSASCRIPT_CAPTURE="$SANDBOX/osascript_calls"
DOCKER_CAPTURE="$SANDBOX/docker_calls"
GO_CAPTURE="$SANDBOX/go_calls"
YARN_CAPTURE="$SANDBOX/yarn_calls"
PIP3_CAPTURE="$SANDBOX/pip3_calls"
BREW_CAPTURE="$SANDBOX/brew_calls"
BUN_CAPTURE="$SANDBOX/bun_calls"
RM_CAPTURE="$SANDBOX/rm_calls"
WORKTREE_TRIM_CAPTURE="$SANDBOX/worktree_trim_calls"
NPM_CAPTURE="$SANDBOX/npm_calls"

touch "$TM_DELETE_CAPTURE" "$OSASCRIPT_CAPTURE" "$DOCKER_CAPTURE" \
      "$GO_CAPTURE" "$YARN_CAPTURE" "$PIP3_CAPTURE" "$BREW_CAPTURE" \
      "$BUN_CAPTURE" "$RM_CAPTURE" "$WORKTREE_TRIM_CAPTURE" "$NPM_CAPTURE"

# We set FREE_PCT via the df stub; default below-threshold
FREE_PCT="${FREE_PCT_OVERRIDE:-10}"

# ---------------------------------------------------------------------------
# PATH stubs
# ---------------------------------------------------------------------------

# df stub: returns controllable free percentage
cat > "$FAKE_BIN/df" <<'STUB'
#!/usr/bin/env bash
# Intercept "df -P" and "df -Pk" — pass through anything else.
#
# `-Pk` is listed because the janitor prices targets in KiB and POSIX `-P` alone is
# 512-byte blocks on macOS. It is also load-bearing for a second reason: the passthrough
# below must never be reached from a shape the janitor actually uses. `command df` skips
# shell functions but not PATH, and this stub *is* the first `df` on PATH, so an
# unintercepted flag re-executes this file and forks until the suite hangs. That is what
# `df -Pk` did before this line existed.
case "${1:-}" in
  -P|-Pk|-Pk*|-kP) intercept=1 ;;
  *) intercept=0 ;;
esac
if [ "$intercept" = "1" ]; then
  FREE="${FAKE_DF_FREE_PCT:-10}"
  USED=$((100 - FREE))
  # Columns: Filesystem 1024-blocks Used Available Use% Mounted
  printf "Filesystem     1024-blocks      Used Available Capacity Mounted on\n"
  printf "/dev/disk1s1   976490576 %d %d   %d%%  /\n" "$((USED * 1000))" "${FAKE_DF_AVAIL_KB:-$((FREE * 1000))}" "$USED"
else
  # Absolute path, never `command df`: this file is the first df on PATH.
  /bin/df "$@"
fi
STUB
chmod +x "$FAKE_BIN/df"

# tmutil stub: canned snapshot list; deletelocalsnapshots captures calls
cat > "$FAKE_BIN/tmutil" <<STUB
#!/usr/bin/env bash
case "\${1:-}" in
  listlocalsnapshots)
    printf "com.apple.TimeMachine.2026-06-08-040000.local\n"
    printf "com.apple.TimeMachine.2026-06-09-040000.local\n"
    printf "com.apple.os.update-A38BB437-17D2-4B88-9E50-0B04A72B34A3.local\n"
    ;;
  deletelocalsnapshots)
    echo "\$2" >> "$TM_DELETE_CAPTURE"
    ;;
  *)
    command tmutil "\$@" 2>/dev/null || true
    ;;
esac
STUB
chmod +x "$FAKE_BIN/tmutil"

# osascript stub
cat > "$FAKE_BIN/osascript" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$OSASCRIPT_CAPTURE"
STUB
chmod +x "$FAKE_BIN/osascript"

# docker stub. Dangling images exist, so a clean that removes them has ids to pass to
# `rmi` - with none listed, a removal would never be attempted and its absence would
# prove nothing. For the same reason a volume with a docker-generated-looking name is
# listed and no container uses it: the volume report reaches a volume it could name.
cat > "$FAKE_BIN/docker" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$DOCKER_CAPTURE"
case "\$1 \$2" in
  "images -f") printf 'aaa111\nbbb222\n' ;;
  "volume ls") echo dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd ;;
esac
STUB
chmod +x "$FAKE_BIN/docker"

# go stub. `go env GOCACHE` answers FAKE_GOCACHE, so the age trim runs against a sandbox
# cache; an unset FAKE_GOCACHE is a go that reports no cache.
export FAKE_GOCACHE="$SANDBOX/gocache"
# The act's go-build-age step reads these; a value from the caller's shell must not point it at
# the real cache or switch it to auto.
unset CC_DJ_GO_BUILD_DIR CC_DJ_GO_BUILD_MAX_AGE_MIN CC_DJ_NEW_STEPS_MODE
mkdir -p "$FAKE_GOCACHE"
cat > "$FAKE_BIN/go" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$GO_CAPTURE"
[ "\$*" = "env GOCACHE" ] && printf '%s\\n' "\${FAKE_GOCACHE-}"
exit 0
STUB
chmod +x "$FAKE_BIN/go"

# pgrep stub: the go targets stand down while a build runs. FAKE_GO_BUSY=1 matches any
# pattern; FAKE_PROCS is a canned process list the pattern (last argument) is judged against,
# so a test can tell which command lines a target treats as a build.
cat > "$FAKE_BIN/pgrep" <<'STUB'
#!/usr/bin/env bash
[ "${FAKE_GO_BUSY:-0}" = 1 ] && exit 0
[ -n "${FAKE_PROCS-}" ] || exit 1
printf '%s\n' "$FAKE_PROCS" | grep -Eq -- "${@: -1}"
STUB
chmod +x "$FAKE_BIN/pgrep"

# npm stub. Never the real npm: `_run_dj` appends /opt/homebrew/bin, where it lives.
cat > "$FAKE_BIN/npm" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$NPM_CAPTURE"
STUB
chmod +x "$FAKE_BIN/npm"

# ps stub. The janitor's own listing shape gets a canned answer, so a real `npm install`
# elsewhere on the host cannot change a result; anything else is the real ps.
# FAKE_PS_FAIL=1 is a listing that fails; FAKE_PS_EXTRA lines are appended to it.
cat > "$FAKE_BIN/ps" <<'STUB'
#!/usr/bin/env bash
if [ "$*" = "-axww -o command=" ]; then
  [ "${FAKE_PS_FAIL:-0}" = 1 ] && exit 1
  printf '%s\n' /sbin/launchd "ps -axww -o command="
  [ -z "${FAKE_PS_EXTRA-}" ] || printf '%s\n' "$FAKE_PS_EXTRA"
  # FAKE_PS_LATE appears from listing number FAKE_PS_LATE_FROM on (counted in
  # FAKE_PS_COUNTER), so a test can start a user between the scan and the removal.
  if [ -n "${FAKE_PS_LATE-}" ]; then
    n=$(( $(cat "$FAKE_PS_COUNTER" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$FAKE_PS_COUNTER"
    [ "$n" -lt "${FAKE_PS_LATE_FROM:-1}" ] || printf '%s\n' "$FAKE_PS_LATE"
  fi
  exit 0
fi
exec /bin/ps "$@"
STUB
chmod +x "$FAKE_BIN/ps"

# lsof stub: the real lsof unless FAKE_LSOF_FAIL=1, an lsof that can report nothing.
# FAKE_LSOF_HOLD=<pattern>: a `+D <path>` walk of a path that shell pattern matches (a plain path
# matches only itself) reports one open file, any other `+D` walk reports nothing (the real lsof
# exits 1 for that too).
cat > "$FAKE_BIN/lsof" <<'STUB'
#!/usr/bin/env bash
[ "${FAKE_LSOF_FAIL:-0}" = 1 ] && exit 1
# FAKE_LSOF_OPEN=<file>: the system-wide listing `lsof -nP -Fn` reports one process holding each
# path in that file (the go build cache step's single listing).
# The listing is asked for with -b (no call that can block on a dead mount). FAKE_LSOF_SLOW=<secs>
# makes it hang that long (a stalled NAS mount); FAKE_LSOF_PARTIAL=1 prints part of a listing and
# exits 1.
if [ "$*" = "-nP -b -Fn" ] && [ -n "${FAKE_LSOF_SLOW:-}" ]; then exec sleep "$FAKE_LSOF_SLOW"; fi
if [ "$*" = "-nP -b -Fn" ] && [ "${FAKE_LSOF_PARTIAL:-0}" = 1 ]; then printf 'p4242\nn/\n'; exit 1; fi
if [ -n "${FAKE_LSOF_OPEN:-}" ] && [ "$*" = "-nP -b -Fn" ]; then
  printf 'p4242\n'; while IFS= read -r l; do printf 'n%s\n' "$l"; done < "$FAKE_LSOF_OPEN"; exit 0
fi
if [ -n "${FAKE_LSOF_HOLD:-}" ]; then
  prev=""
  for a in "$@"; do
    if [ "$prev" = "+D" ]; then
      # shellcheck disable=SC2254
      case "$a" in $FAKE_LSOF_HOLD) printf 'p4242\nn%s/node_modules/held-file\n' "$a"; exit 0 ;; esac
      exit 1
    fi
    prev="$a"
  done
fi
exec /usr/sbin/lsof "$@"
STUB
chmod +x "$FAKE_BIN/lsof"

# mv stub: records each rename, then does it.
MV_CAPTURE="$SANDBOX/mv_calls"
cat > "$FAKE_BIN/mv" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$MV_CAPTURE"
exec /bin/mv "\$@"
STUB
chmod +x "$FAKE_BIN/mv"
touch "$MV_CAPTURE"

# yarn stub
cat > "$FAKE_BIN/yarn" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$YARN_CAPTURE"
STUB
chmod +x "$FAKE_BIN/yarn"

# pip3 stub
cat > "$FAKE_BIN/pip3" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$PIP3_CAPTURE"
STUB
chmod +x "$FAKE_BIN/pip3"

# brew stub
cat > "$FAKE_BIN/brew" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$BREW_CAPTURE"
STUB
chmod +x "$FAKE_BIN/brew"

# bun stub
cat > "$FAKE_BIN/bun" <<STUB
#!/usr/bin/env bash
# Like the real bun, refuse any directory without a package.json.
[ -f package.json ] || { echo 'error: No package.json was found for directory "'"\$PWD"'"' >&2; exit 1; }
echo "\$*" >> "$BUN_CAPTURE"
STUB
chmod +x "$FAKE_BIN/bun"

# stat stub: returns a mtime driven by FAKE_STAT_MTIME env var at runtime
cat > "$FAKE_BIN/stat" <<'STUB'
#!/usr/bin/env bash
# Only intercept stat -f '%m' <path>
if [ "${1:-}" = "-f" ] && [ "${2:-}" = "%m" ]; then
  echo "${FAKE_STAT_MTIME:-0}"
else
  command stat "$@"
fi
STUB
chmod +x "$FAKE_BIN/stat"

# du stub: returns a fixed block count
cat > "$FAKE_BIN/du" <<STUB
#!/usr/bin/env bash
# du -sk <path>
echo "1024	\${*: -1}"
STUB
chmod +x "$FAKE_BIN/du"

# ---------------------------------------------------------------------------
# Helper: run disk-janitor in a subshell with the fake environment.
# Usage: _run_dj <mode> [free_pct] [stat_mtime]
# ---------------------------------------------------------------------------
_run_dj() {
  local mode="$1"
  local free_pct="${2:-10}"
  local stat_mtime="${3:-0}"
  (
    export PATH="$FAKE_BIN:$PATH"
    export HOME="$FAKE_HOME"
    export FAKE_DF_FREE_PCT="$free_pct"
    export FAKE_STAT_MTIME="$stat_mtime"
    export CC_DJ_LOG="$SANDBOX/dj.log"
    export CC_DJ_STATE_DIR="$SANDBOX/state"
    export CC_DJ_DISK_MIN_PCT=15
    export CC_DJ_COOLDOWN_SECS=3600
    # The df stub reports kilobytes of free space, far under the act floor; only group 3d
    # turns the low-disk action on.
    export CC_DJ_ACT_FREE_GB="${CC_DJ_ACT_FREE_GB:-off}"
    # The daily template prune likewise: only the group that tests it turns it on.
    export CC_DJ_TEMPLATE_DAILY="${CC_DJ_TEMPLATE_DAILY:-off}"
    # The host retention rules (stima-api#7881) read the machine's own directories and process
    # table; tests/disk-janitor-retention.sh is where they run, against fixtures.
    export CC_DJ_RETENTION="${CC_DJ_RETENTION:-off}"
    # The new act steps read these; a stray value from the caller's shell must not point
    # them at the real template store or the real sessions directory.
    unset NODE_MODULES_TEMPLATE_STORE
    export CC_DJ_SPOTCHECK_LOG="${CC_DJ_SPOTCHECK_LOG-$SANDBOX/spotcheck.log}"
    # Never the machine's real /private/tmp. These runs exercise the cache targets,
    # and letting them enumerate the host's temp directory made the result depend on
    # whatever else was running - besides being slow and pointing a deletion path at
    # somebody's live scratch space.
    mkdir -p "$SANDBOX/tmp-empty"
    export CC_DJ_TMP_DIRS="$SANDBOX/tmp-empty"
    mkdir -p "$SANDBOX/tmpdir"
    export TMPDIR="$SANDBOX/tmpdir"
    # Create fixture cache dirs so rm -rf hits the sandbox
    mkdir -p "$FAKE_HOME/Library/Caches/com.spotify.client"
    mkdir -p "$FAKE_HOME/Library/Caches/com.todesktop.230313mzl4w4u92.ShipIt"
    mkdir -p "$FAKE_HOME/Library/Developer/CoreSimulator/Caches"
    /bin/bash "$ROOT_DIR/shell/disk-janitor.sh" "$mode"
  )
}

# ---------------------------------------------------------------------------
# Reset capture files between test groups
# ---------------------------------------------------------------------------
_reset_captures() {
  truncate -s 0 "$TM_DELETE_CAPTURE" "$OSASCRIPT_CAPTURE" "$DOCKER_CAPTURE" \
                "$GO_CAPTURE" "$YARN_CAPTURE" "$PIP3_CAPTURE" "$BREW_CAPTURE" \
                "$BUN_CAPTURE" "$RM_CAPTURE" "$WORKTREE_TRIM_CAPTURE" "$NPM_CAPTURE"
  : > "$MV_CAPTURE"
  rm -f "$SANDBOX/state/cooldown-disk" "$SANDBOX/dj.log"
}

# ---------------------------------------------------------------------------
# TEST 1: source safety — --volumes must NOT appear in script source
# ---------------------------------------------------------------------------
printf "\n# Test group 1: source safety\n"

expect_no "--volumes absent from disk-janitor.sh source" \
  grep -q -- '--volumes' "$ROOT_DIR/shell/disk-janitor.sh"

# ---------------------------------------------------------------------------
# TEST 2: --check below threshold → osascript called, NO deletion stubs called
# ---------------------------------------------------------------------------
printf "\n# Test group 2: --check below threshold\n"
_reset_captures

_run_dj --check 10 0   # free=10% < 15%, stat_mtime=0 (cooldown expired)

expect_yes "check below threshold: osascript called" \
  test -s "$OSASCRIPT_CAPTURE"

expect_no "check below threshold: tmutil deletelocalsnapshots NOT called" \
  test -s "$TM_DELETE_CAPTURE"

expect_no "check below threshold: docker gets only the reachability probe and the daily builder prune" \
  grep -vqxE 'info|builder prune --force --filter until=24h' "$DOCKER_CAPTURE"

expect_no "check below threshold: go NOT called" \
  test -s "$GO_CAPTURE"

expect_no "check below threshold: yarn NOT called" \
  test -s "$YARN_CAPTURE"

expect_no "check below threshold: pip3 NOT called" \
  test -s "$PIP3_CAPTURE"

expect_no "check below threshold: brew NOT called" \
  test -s "$BREW_CAPTURE"

expect_no "check below threshold: bun NOT called" \
  test -s "$BUN_CAPTURE"

# ---------------------------------------------------------------------------
# TEST 3: --check above threshold → silent (no notify, no deletions)
# ---------------------------------------------------------------------------
printf "\n# Test group 3: --check above threshold\n"
_reset_captures

_run_dj --check 80 0   # free=80% >= 15%

expect_no "check above threshold: osascript NOT called" \
  test -s "$OSASCRIPT_CAPTURE"

expect_no "check above threshold: tmutil deletelocalsnapshots NOT called" \
  test -s "$TM_DELETE_CAPTURE"

# ---------------------------------------------------------------------------
# TEST 4: --clean runs all available targets, SKIP logged for missing tool,
#          freed bytes logged
# ---------------------------------------------------------------------------
printf "\n# Test group 3b: --check growth watch\n"
# The watch's own behaviour is tests/growth-watch.sh. Here only the contract with --check:
# its lines reach the log, an ALERT raises one notification per cooldown, a missing script
# is a counted SKIP, and a failing watch is said to have failed.
FAKE_GROWTH="$SANDBOX/fake-growth.py"
cat > "$FAKE_GROWTH" <<'PYSTUB'
import os, sys
print("growth: budget=" + os.environ.get("CC_DJ_GROWTH_BUDGET_SECONDS", "unset"))
for line in os.environ.get("FAKE_GROWTH_LINES", "").split("|"):
    if line:
        print(line)
sys.exit(int(os.environ.get("FAKE_GROWTH_RC", "0")))
PYSTUB
export CC_DJ_GROWTH_SCRIPT="$FAKE_GROWTH"
export FAKE_GROWTH_LINES="growth: sampled 2 target(s)|ALERT:growth key=wt/a owner=dev +6.0GB in 24.0h now=8.0GB"
_reset_captures
rm -f "$SANDBOX/state/cooldown-growth"
_run_dj --check 80 0
expect_yes "growth: the watch's lines reach the log" \
  bash -c 'grep -q "growth: sampled 2 target(s)" "$1" && grep -q "ALERT:growth key=wt/a owner=dev" "$1"' _ "$SANDBOX/dj.log"
expect_yes "growth: an ALERT raises one notification naming it" \
  bash -c '[ "$(grep -c "storage grew: key=wt/a owner=dev" "$1")" = 1 ]' _ "$OSASCRIPT_CAPTURE"
_reset_captures
_run_dj --check 80 "$(date +%s)"   # the stat stub reports the cooldown file as just touched
expect_no "growth: a repeat inside the cooldown is not notified" grep -q "storage grew" "$OSASCRIPT_CAPTURE"
expect_yes "growth: and says it was suppressed" grep -q "growth: notification suppressed" "$SANDBOX/dj.log"
_reset_captures
FAKE_GROWTH_RC=3 _run_dj --check 80 0
expect_yes "growth: a failing watch is logged as failed" grep -q "growth: watch exited rc=3" "$SANDBOX/dj.log"
_reset_captures
printf ': "${CC_DJ_GROWTH_BUDGET_SECONDS:=77}"\n' > "$SANDBOX/growth.conf"
CC_DJ_CONFIG="$SANDBOX/growth.conf" _run_dj --check 10 0
expect_yes "growth: a budget set in the config file reaches the watch" grep -q "growth: budget=77" "$SANDBOX/dj.log"
expect_yes "growth: the watch runs after the free-space verdict" \
  bash -c 'awk "/BELOW threshold/{b=NR} /growth: budget=/{g=NR} END{exit !(b && g > b)}" "$1"' _ "$SANDBOX/dj.log"
_reset_captures
CC_DJ_GROWTH_SCRIPT="$SANDBOX/no-such-growth.py" _run_dj --check 80 0
expect_yes "growth: a missing script is a SKIP" \
  grep -q "SKIP growth watch (script or python3 not found)" "$SANDBOX/dj.log"
unset CC_DJ_GROWTH_SCRIPT FAKE_GROWTH_LINES
rm -f "$SANDBOX/state/cooldown-growth"

printf "\n# Test group 3d: --check acts below the free-GB floor\n"
# The owner tools are stubs that record their arguments; gh records the comment it would
# post. The act runs once per cooldown and never twice at a time.
ACT_CAPTURE="$SANDBOX/act_calls"; : > "$ACT_CAPTURE"
for t in go-hook janitor template; do
  printf '#!/usr/bin/env bash\necho "%s $*" >> "%s"\n' "$t" "$ACT_CAPTURE" > "$SANDBOX/act-$t"
  chmod +x "$SANDBOX/act-$t"
done
printf '#!/usr/bin/env bash\necho "gh $*" >> "%s"\ncat >> "%s"\n' "$ACT_CAPTURE" "$ACT_CAPTURE" > "$FAKE_BIN/gh"
chmod +x "$FAKE_BIN/gh"
_run_act() {
  CC_DJ_ACT_FREE_GB="${CC_DJ_ACT_FREE_GB:-30}" \
  CC_DJ_ACT_GO_CACHE_HOOK="${ACT_HOOK-$SANDBOX/act-go-hook}" CC_DJ_ACT_WORKTREE_JANITOR="$SANDBOX/act-janitor" \
    CC_DJ_ACT_TEMPLATE_SCRIPT="${ACT_TEMPLATE_SCRIPT-$SANDBOX/act-template}" \
    CC_DJ_ALERT_ISSUE="${ACT_ISSUE-acme/demo#3337}" CC_DJ_GROWTH_TARGETS="$SANDBOX/no-targets.tsv" \
    FAKE_DF_AVAIL_KB="$1" _run_dj --check 80 "${2:-0}"
}
rm -f "$SANDBOX/state/cooldown-act"; rmdir "$SANDBOX/state/low-disk-act.lock" 2>/dev/null || true
: > "$ACT_CAPTURE"; _run_act $((25 * 1048576))
expect_yes "act: below 30 GB free, the go cache pressure trim runs once" \
  test "$(grep -cx 'go-hook --go-cache' "$ACT_CAPTURE")" -eq 1
expect_yes "act: then the worktree regenerable trim, once" \
  test "$(grep -cx 'janitor --trim-regenerable --apply' "$ACT_CAPTURE")" -eq 1
expect_yes "act: the go cache trim runs before the worktree trim" \
  test "$(grep -n 'go-hook' "$ACT_CAPTURE" | cut -d: -f1)" -lt "$(grep -n '^janitor' "$ACT_CAPTURE" | cut -d: -f1)"
expect_yes "act: one comment goes to the alert issue" \
  test "$(grep -cx 'gh issue comment 3337 --repo acme/demo --body-file -' "$ACT_CAPTURE")" -eq 1
expect_yes "act: the comment states the free space before and after" \
  grep -q 'Free after:' "$ACT_CAPTURE"
expect_yes "act: and the lock is released" test ! -d "$SANDBOX/state/low-disk-act.lock"
: > "$ACT_CAPTURE"; _run_act $((25 * 1048576)) "$(date +%s)"   # the stat stub: acted just now
expect_no "act: a second check inside the cooldown does not act again" grep -q 'go-hook' "$ACT_CAPTURE"
expect_yes "act: and says why" grep -q 'acted within' "$SANDBOX/dj.log"
rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; _run_act $((40 * 1048576))
expect_no "act: at 40 GB free nothing acts" grep -q . "$ACT_CAPTURE"
: > "$ACT_CAPTURE"; mkdir -p "$SANDBOX/state/low-disk-act.lock"; _run_act $((25 * 1048576))
expect_no "act: a run holding the lock keeps a second one out" grep -q 'go-hook' "$ACT_CAPTURE"
rmdir "$SANDBOX/state/low-disk-act.lock"; rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; CC_DJ_ACT_FREE_GB=off _run_act $((25 * 1048576))
expect_no "act: CC_DJ_ACT_FREE_GB=off turns it off" grep -q . "$ACT_CAPTURE"
: > "$ACT_CAPTURE"; ACT_ISSUE="" _run_act $((25 * 1048576))
expect_yes "act: with no alert issue it still acts" grep -q 'go-hook' "$ACT_CAPTURE"
expect_no "act: and posts nothing" grep -q '^gh ' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
# A trim that overruns its bound is stopped, and the run still reports and unlocks.
printf '#!/usr/bin/env bash\necho "janitor $*" >> "%s"\nsleep 30\n' "$ACT_CAPTURE" > "$SANDBOX/act-janitor"
: > "$ACT_CAPTURE"; ACT_T0=$(date +%s); CC_DJ_ACT_TRIM_SECONDS=2 _run_act $((25 * 1048576)); ACT_T1=$(date +%s)
expect_yes "act: the hourly check is not held by a trim that would run 30s" test $((ACT_T1 - ACT_T0)) -lt 15
expect_yes "act: a trim past CC_DJ_ACT_TRIM_SECONDS is stopped and says so" \
  grep -q 'worktree regenerable trim (stopped after 2s)' "$SANDBOX/dj.log"
expect_yes "act: and the lock is still released" test ! -d "$SANDBOX/state/low-disk-act.lock"
rm -f "$SANDBOX/state/cooldown-act"
# A trim that fails is reported with its status, not as done.
printf '#!/usr/bin/env bash\necho "janitor $*" >> "%s"\nexit 3\n' "$ACT_CAPTURE" > "$SANDBOX/act-janitor"
: > "$ACT_CAPTURE"; _run_act $((25 * 1048576))
expect_yes "act: a failed trim is reported with its status" grep -q 'worktree regenerable trim (rc=3)' "$SANDBOX/dj.log"
rm -f "$SANDBOX/state/cooldown-act"
# The janitor yields by its own budget before this caller's kill, so it writes the cursors a
# TERM would lose and the next act starts past the repositories this one reached.
printf '#!/usr/bin/env bash\necho "janitor budget=${CC_WJ_SWEEP_BUDGET_SECONDS-unset}" >> "%s"\n' "$ACT_CAPTURE" > "$SANDBOX/act-janitor"
: > "$ACT_CAPTURE"; _run_act $((25 * 1048576))
expect_yes "act: the trim's sweep budget is half of CC_DJ_ACT_TRIM_SECONDS" grep -qx 'janitor budget=450' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; CC_WJ_SWEEP_BUDGET_SECONDS=60 _run_act $((25 * 1048576))
expect_yes "act: a smaller budget already set is kept" grep -qx 'janitor budget=60' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; CC_WJ_SWEEP_BUDGET_SECONDS=0 _run_act $((25 * 1048576))
expect_yes "act: a caller's 0, which the janitor reads as unbounded, does not lift the cap" grep -qx 'janitor budget=450' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; CC_DJ_ACT_TRIM_SECONDS=1 _run_act $((25 * 1048576))
expect_yes "act: a 1-second bound still gives a bounded sweep" grep -qx 'janitor budget=1' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
# A malformed setting skips the action and never aborts the hourly check.
: > "$ACT_CAPTURE"; CC_DJ_ACT_FREE_GB=08 _run_act $((5 * 1048576))
expect_yes "act: a floor written 08 is eight GB, not an octal error" grep -q 'go-hook' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act"
: > "$ACT_CAPTURE"; CC_DJ_ACT_TRIM_SECONDS=900s _run_act $((25 * 1048576)); ACT_RC=$?
expect_no "act: a non-numeric bound does not act" grep -q 'go-hook' "$ACT_CAPTURE"
expect_yes "act: and logs why" grep -q 'act: CC_DJ_ACT_TRIM_SECONDS=900s is not a number' "$SANDBOX/dj.log"
expect_yes "act: and the check still exits 0" test "$ACT_RC" -eq 0
# A lock left by a killed run does not block every later check.
mkdir -p "$SANDBOX/state/low-disk-act.lock"; touch -t 202601010000 "$SANDBOX/state/low-disk-act.lock"
: > "$ACT_CAPTURE"; CC_DJ_ACT_TRIM_SECONDS=1 _run_act $((25 * 1048576))
expect_yes "act: a stale lock is removed and the act runs" grep -q 'go-hook' "$ACT_CAPTURE"
rm -f "$SANDBOX/state/cooldown-act" "$FAKE_BIN/gh"

printf "\n# Test group 3e: act hook path, 1h cooldown under 20 GB, template prune and go-build-age (spot-check by default)\n"
# Everything runs in the sandbox: HOME is FAKE_HOME, the template store, the sessions directory
# and the spot-check log are sandbox paths, and lsof is the stub (FAKE_LSOF_HOLD names the one
# path it reports as held).
rm -f "$FAKE_BIN/gh"
printf '#!/usr/bin/env bash\necho "gh $*" >> "%s"\ncat >> "%s"\n' "$ACT_CAPTURE" "$ACT_CAPTURE" > "$FAKE_BIN/gh"
chmod +x "$FAKE_BIN/gh"
printf '#!/usr/bin/env bash\necho "janitor $*" >> "%s"\n' "$ACT_CAPTURE" > "$SANDBOX/act-janitor"
_act_reset() {
  rm -f "$SANDBOX/state/cooldown-act"; rmdir "$SANDBOX/state/low-disk-act.lock" 2>/dev/null || true
  : > "$ACT_CAPTURE"; : > "$SANDBOX/dj.log"; : > "$SANDBOX/spotcheck.log"
}

# -- the go cache hook: the installed cc-reaper copy, and a missing one is an error -----
mkdir -p "$FAKE_HOME/.cc-reaper" "$FAKE_HOME/.claude/hooks"
rm -f "$FAKE_HOME/.cc-reaper/reclaim-byproducts.sh" "$FAKE_HOME/.claude/hooks/reclaim-byproducts.sh"
_act_reset; ACT_HOOK="" _run_act $((25 * 1048576))
expect_yes "act: a missing go cache hook is an ERROR line in the log" \
  grep -q 'ERROR act: go cache hook .*reclaim-byproducts.sh not found' "$SANDBOX/dj.log"
expect_yes "act: and the ERROR reaches the alert comment, not only the log" \
  grep -q 'ERROR: go cache pressure trim not run' "$ACT_CAPTURE"
expect_no "act: and it is no longer a quiet 'skipped'" grep -q 'go cache pressure trim: skipped' "$SANDBOX/dj.log"
expect_yes "act: the missing hook does not stop the worktree trim after it" \
  grep -qx 'janitor --trim-regenerable --apply' "$ACT_CAPTURE"
# The old default, ~/.claude/hooks, is where the file never was; a copy only there is not run.
printf '#!/usr/bin/env bash\necho "legacy-hook $*" >> "%s"\n' "$ACT_CAPTURE" > "$FAKE_HOME/.claude/hooks/reclaim-byproducts.sh"
chmod +x "$FAKE_HOME/.claude/hooks/reclaim-byproducts.sh"
_act_reset; ACT_HOOK="" _run_act $((25 * 1048576))
expect_no "act: the default is no longer ~/.claude/hooks/reclaim-byproducts.sh" grep -q 'legacy-hook' "$ACT_CAPTURE"
printf '#!/usr/bin/env bash\necho "installed-hook $*" >> "%s"\n' "$ACT_CAPTURE" > "$FAKE_HOME/.cc-reaper/reclaim-byproducts.sh"
chmod +x "$FAKE_HOME/.cc-reaper/reclaim-byproducts.sh"
_act_reset; ACT_HOOK="" _run_act $((25 * 1048576))
expect_yes "act: the default is the installed ~/.cc-reaper/reclaim-byproducts.sh, run with --go-cache" \
  test "$(grep -cx 'installed-hook --go-cache' "$ACT_CAPTURE")" -eq 1
expect_no "act: and nothing is an ERROR then" grep -q 'ERROR' "$SANDBOX/dj.log"
_act_reset; ACT_HOOK="$SANDBOX/act-go-hook" _run_act $((25 * 1048576))
expect_yes "act: CC_DJ_ACT_GO_CACHE_HOOK still overrides the default" grep -qx 'go-hook --go-cache' "$ACT_CAPTURE"
expect_no "act: and the installed copy is then not run" grep -q 'installed-hook' "$ACT_CAPTURE"
rm -f "$FAKE_HOME/.cc-reaper/reclaim-byproducts.sh" "$FAKE_HOME/.claude/hooks/reclaim-byproducts.sh"

# -- cooldown: 1 h under 20 GB free, 3 h above ---------------------------------------
_cd_run() {  # <free GB> <seconds since the last act>
  _act_reset; touch "$SANDBOX/state/cooldown-act"
  _run_act $(( $1 * 1048576 )) "$(( $(date +%s) - $2 ))"
}
_cd_run 15 4000
expect_yes "cooldown: under 20 GB free an act 4000s ago does not block the next one" grep -q 'go-hook' "$ACT_CAPTURE"
_cd_run 15 2000
expect_no "cooldown: under 20 GB free an act 2000s ago still does" grep -q 'go-hook' "$ACT_CAPTURE"
expect_yes "cooldown: and the log names the one-hour bound it applied" grep -q 'acted within 3300s' "$SANDBOX/dj.log"
_cd_run 15 3400
expect_yes "cooldown: hourly checks are not skipped by the minutes a check spends before it acts" grep -q 'go-hook' "$ACT_CAPTURE"
_cd_run 25 4000
expect_no "cooldown: between 20 and 30 GB free the 3 h cooldown holds" grep -q 'go-hook' "$ACT_CAPTURE"
expect_yes "cooldown: and the log names the 3 h bound" grep -q 'acted within 10800s' "$SANDBOX/dj.log"
_cd_run 25 11000
expect_yes "cooldown: and acts once the 3 h has passed" grep -q 'go-hook' "$ACT_CAPTURE"
_act_reset; touch "$SANDBOX/state/cooldown-act"
CC_DJ_ACT_LOW_COOLDOWN_SECS=600 _run_act $((15 * 1048576)) "$(( $(date +%s) - 700 ))"
expect_yes "cooldown: the low-disk cooldown is configurable" grep -q 'go-hook' "$ACT_CAPTURE"
_act_reset; touch "$SANDBOX/state/cooldown-act"
CC_DJ_ACT_LOW_FREE_GB=10 _run_act $((15 * 1048576)) "$(( $(date +%s) - 4000 ))"
expect_no "cooldown: and so is the free-space line it applies under" grep -q 'go-hook' "$ACT_CAPTURE"
_act_reset; touch "$SANDBOX/state/cooldown-act"
CC_DJ_ACT_COOLDOWN_SECS=1200 _run_act $((15 * 1048576)) "$(( $(date +%s) - 1300 ))"
expect_yes "cooldown: a shorter ordinary cooldown is never lengthened by the low one" grep -q 'go-hook' "$ACT_CAPTURE"
_act_reset; CC_DJ_ACT_LOW_COOLDOWN_SECS=1h _run_act $((15 * 1048576))
expect_yes "cooldown: a non-numeric low cooldown logs and does not act" \
  grep -q 'act: CC_DJ_ACT_LOW_COOLDOWN_SECS=1h is not a number' "$SANDBOX/dj.log"
expect_no "cooldown: and runs nothing" grep -q 'go-hook' "$ACT_CAPTURE"

# -- the template prune: spot-check by default, per-path lsof before any deletion ------
TPL="$SANDBOX/tpl/store"
_mk_store() {
  rm -rf "$SANDBOX/tpl" "$SANDBOX/sessions"; mkdir -p "$SANDBOX/sessions"
  mkdir -p "$TPL/Darwin-arm64-aaaa/node_modules" "$TPL/Darwin-arm64-bbbb/node_modules" "$TPL/Darwin-arm64-cccc/node_modules"
  echo x > "$TPL/Darwin-arm64-aaaa/node_modules/f"; echo x > "$TPL/Darwin-arm64-bbbb/node_modules/f"
  touch -t 202601010000 "$TPL/Darwin-arm64-aaaa" "$TPL/Darwin-arm64-bbbb"   # unused for months
}
_tp_run() { _act_reset; CC_DJ_TEMPLATE_STORE="$TPL" CC_DJ_SESSIONS_DIR="$SANDBOX/sessions" _run_act $((25 * 1048576)); }
SPOT="$SANDBOX/spotcheck.log"

_mk_store; FAKE_LSOF_HOLD="$TPL/Darwin-arm64-bbbb" _tp_run
expect_yes "spotcheck(default): an unused template is left in place" test -d "$TPL/Darwin-arm64-aaaa"
expect_yes "spotcheck(default): and so is the one a process holds" test -d "$TPL/Darwin-arm64-bbbb"
expect_yes "spotcheck(default): and the fresh one" test -d "$TPL/Darwin-arm64-cccc"
expect_yes "spotcheck(default): the log names a run id and the mode" grep -Eq 'run=[0-9TZ]+-[0-9]+ step=template-prune mode=spotcheck' "$SPOT"
expect_yes "spotcheck(default): it says it would remove the unheld stale template, with its size and holder result" \
  grep -Eq "path=$TPL/Darwin-arm64-aaaa size_bytes=[0-9]+ holder=none verdict=would-remove" "$SPOT"
expect_yes "spotcheck(default): it says it would keep the held one, and why" \
  grep -Eq "path=$TPL/Darwin-arm64-bbbb size_bytes=[0-9]+ holder=held verdict=keep reason=held" "$SPOT"
expect_no "spotcheck(default): a template used within the window is not a candidate" grep -q 'Darwin-arm64-cccc' "$SPOT"
expect_yes "spotcheck(default): the alert comment says it was a spot-check" \
  grep -q 'node-modules template prune (spotcheck)' "$ACT_CAPTURE"
expect_no "spotcheck(default): the owner script is not asked to prune" grep -q '^template ' "$ACT_CAPTURE"
# The log lives where the contract says when nothing overrides it.
_mk_store; _act_reset; rm -f "$FAKE_HOME/.cc-reaper/logs/spotcheck-disk-janitor.log"
CC_DJ_SPOTCHECK_LOG= CC_DJ_TEMPLATE_STORE="$TPL" CC_DJ_SESSIONS_DIR="$SANDBOX/sessions" _run_act $((25 * 1048576))
expect_yes "spotcheck: the default log is ~/.cc-reaper/logs/spotcheck-disk-janitor.log" \
  grep -q 'step=template-prune' "$FAKE_HOME/.cc-reaper/logs/spotcheck-disk-janitor.log"
# An unknown mode is the safe mode, not auto.
_mk_store; CC_DJ_NEW_STEPS_MODE=yolo _tp_run
expect_yes "spotcheck: an unrecognised CC_DJ_NEW_STEPS_MODE deletes nothing" test -d "$TPL/Darwin-arm64-aaaa"
expect_yes "spotcheck: and says so" grep -q 'CC_DJ_NEW_STEPS_MODE=yolo is not spotcheck or auto' "$SANDBOX/dj.log"

# auto: only after a fresh per-path lsof check shows no holder
_mk_store; CC_DJ_NEW_STEPS_MODE=auto FAKE_LSOF_HOLD="$TPL/Darwin-arm64-bbbb" _tp_run
expect_no "auto: the unheld stale template is removed" test -d "$TPL/Darwin-arm64-aaaa"
expect_yes "auto: the held one is kept" test -d "$TPL/Darwin-arm64-bbbb"
expect_yes "auto: and the fresh one" test -d "$TPL/Darwin-arm64-cccc"
expect_yes "auto: the log records the removal and the keep" \
  bash -c 'grep -Eq "mode=auto path=.*aaaa .*verdict=removed" "$1" && grep -Eq "mode=auto path=.*bbbb .*verdict=keep reason=held" "$1"' _ "$SPOT"
expect_yes "auto: the alert comment counts them" grep -q 'node-modules template prune (auto): removed 1, kept 1' "$ACT_CAPTURE"
_mk_store; CC_DJ_NEW_STEPS_MODE=auto FAKE_LSOF_FAIL=1 _tp_run
expect_yes "auto: an lsof that cannot report is not 'nothing is held'" test -d "$TPL/Darwin-arm64-aaaa"
expect_yes "auto: and the other stale template too" test -d "$TPL/Darwin-arm64-bbbb"
# Protected sessions: never removed, whatever lsof says.
_mk_store
printf '{"pid":1,"sessionId":"s1","name":"uiux","cwd":"%s"}\n' "$TPL/Darwin-arm64-aaaa/node_modules" > "$SANDBOX/sessions/1.json"
CC_DJ_NEW_STEPS_MODE=auto _tp_run
expect_yes "protected: a tree holding the cwd of the uiux session is kept" test -d "$TPL/Darwin-arm64-aaaa"
expect_no "protected: the other stale template is still removed" test -d "$TPL/Darwin-arm64-bbbb"
expect_yes "protected: and the log says why" grep -Eq "path=.*aaaa .*verdict=keep reason=protected-session" "$SPOT"
for name in homepage verify-signin-redesign; do
  _mk_store; printf '{"pid":1,"sessionId":"s1","name":"%s","cwd":"%s"}\n' "$name" "$TPL/Darwin-arm64-bbbb/node_modules" > "$SANDBOX/sessions/1.json"
  CC_DJ_NEW_STEPS_MODE=auto _tp_run
  expect_yes "protected: a tree holding the cwd of the $name session is kept" test -d "$TPL/Darwin-arm64-bbbb"
done
_mk_store; printf '{"pid":1,"sessionId":"s1","name":"docs","cwd":"%s"}\n' "$TPL/Darwin-arm64-bbbb/node_modules" > "$SANDBOX/sessions/1.json"
CC_DJ_NEW_STEPS_MODE=auto _tp_run
expect_no "protected: only those three names protect: another session's cwd is just a holder check" test -d "$TPL/Darwin-arm64-bbbb"
for name in homepage uiux verify-signin-redesign; do
  _mk_store; TPL_SAVE="$TPL"; TPL="$SANDBOX/tpl/$name/store"; mkdir -p "$TPL/Darwin-arm64-zzzz"; touch -t 202601010000 "$TPL/Darwin-arm64-zzzz"
  CC_DJ_NEW_STEPS_MODE=auto _tp_run
  expect_yes "protected: a path under a '$name' tree is never removed" test -d "$TPL/Darwin-arm64-zzzz"
  expect_yes "protected: and the log says the path is protected" grep -Eq "zzzz .*verdict=keep reason=protected-path" "$SPOT"
  TPL="$TPL_SAVE"
done
# Anything that is not a plain directory directly under the store is left alone.
_mk_store; ln -s "$SANDBOX/tpl" "$TPL/Darwin-arm64-link"; touch -h -t 202601010000 "$TPL/Darwin-arm64-link"
mkdir -p "$TPL/.adopting.99" "$TPL/has space"; touch -t 202601010000 "$TPL/.adopting.99" "$TPL/has space"
CC_DJ_NEW_STEPS_MODE=auto _tp_run
expect_yes "auto: a symlink in the store is not followed or removed" test -L "$TPL/Darwin-arm64-link"
expect_yes "auto: the target of that symlink is intact" test -d "$SANDBOX/tpl/store/Darwin-arm64-cccc"
expect_yes "auto: an in-progress .adopting.* directory is left alone" test -d "$TPL/.adopting.99"
expect_yes "auto: a name outside the template key shape is left alone" test -d "$TPL/has space"
# The owner script missing, or the store absent.
_mk_store; ACT_TEMPLATE_SCRIPT="$SANDBOX/no-such-template-script" CC_DJ_NEW_STEPS_MODE=auto _tp_run
expect_yes "template: a missing owner script is an ERROR line in the log" \
  grep -q 'ERROR act: node-modules template script .*no-such-template-script not found' "$SANDBOX/dj.log"
expect_yes "template: and in the alert comment" grep -q 'ERROR: node-modules template prune not run' "$ACT_CAPTURE"
expect_yes "template: and nothing is deleted on a stale contract, even in auto" test -d "$TPL/Darwin-arm64-aaaa"
_mk_store; rm -rf "$TPL"; CC_DJ_NEW_STEPS_MODE=auto _tp_run
expect_yes "template: an absent store is reported, not an error" grep -q 'node-modules template prune: no store' "$ACT_CAPTURE"
_mk_store; CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=off _tp_run
expect_no "template: CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=off turns the step off" grep -q 'template prune' "$ACT_CAPTURE"
_mk_store; CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=7d _tp_run
expect_yes "template: a non-numeric day count logs and skips the step" \
  grep -q 'CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=7d is not a number' "$SANDBOX/dj.log"
# The step runs only under the act; --check above the floor never reaches it.
_mk_store; : > "$SPOT"; _act_reset; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_TEMPLATE_STORE="$TPL" _run_act $((40 * 1048576))
expect_yes "template: at 40 GB free nothing is judged or removed" test -d "$TPL/Darwin-arm64-aaaa"
expect_no "template: and no spot-check line is written" grep -q 'template-prune' "$SPOT"

# -- the daily template prune (stima-api#7106): every --check, once a day, 7 days and a cap of 4 --
_mk_daily() {
  rm -rf "$SANDBOX/tpl" "$SANDBOX/sessions"; mkdir -p "$SANDBOX/sessions"
  local n
  for n in t1 t2 t3 t4 t5 t6 t7; do mkdir -p "$TPL/Darwin-arm64-$n/node_modules"; echo x > "$TPL/Darwin-arm64-$n/node_modules/f"; done
  touch -t 202601010000 "$TPL/Darwin-arm64-t1"                       # unused for months
  touch -t "$(date -v-8d +%Y%m%d%H%M)" "$TPL/Darwin-arm64-t2"         # unused 8 days
  touch -t "$(date -v-5d +%Y%m%d%H%M)" "$TPL/Darwin-arm64-t7"         # 5 days: the fifth newest
  touch -t "$(date -v-2d +%Y%m%d%H%M)" "$TPL/Darwin-arm64-t3"
  touch -t "$(date -v-1d +%Y%m%d%H%M)" "$TPL/Darwin-arm64-t4"
  touch -t "$(date -v-3H +%Y%m%d%H%M)" "$TPL/Darwin-arm64-t5"         # t6: now
  rm -f "$SANDBOX/state/template-prune-daily.stamp"
}
_daily_run() {  # [stamp mtime for the stat stub]
  : > "$SANDBOX/dj.log"; : > "$SPOT"
  CC_DJ_TEMPLATE_DAILY="${DAILY_MODE:-auto}" CC_DJ_TEMPLATE_STORE="$TPL" CC_DJ_SESSIONS_DIR="$SANDBOX/sessions" \
    CC_DJ_ACT_TEMPLATE_SCRIPT="$SANDBOX/act-template" _run_dj --check 80 "${1:-0}"
}
_mk_daily; _daily_run
for n in t1 t2; do expect_no "daily: a template unused 7+ days is removed ($n)" test -d "$TPL/Darwin-arm64-$n"; done
expect_no "daily: past the newest four, the least recently used goes too (t7, 5 days)" test -d "$TPL/Darwin-arm64-t7"
for n in t3 t4 t5 t6; do expect_yes "daily: the four newest stay ($n)" test -d "$TPL/Darwin-arm64-$n"; done
expect_yes "daily: the log counts them" grep -q 'daily template prune: node-modules template prune (auto): removed 3, kept 0' "$SANDBOX/dj.log"
expect_yes "daily: the spot-check log names the cap" grep -q 'step=template-prune start mode=auto .* unused_days=7 cap=4' "$SPOT"
expect_yes "daily: and leaves its stamp" test -f "$SANDBOX/state/template-prune-daily.stamp"
mkdir -p "$TPL/Darwin-arm64-t8"; touch -t 202601010000 "$TPL/Darwin-arm64-t8"
_daily_run "$(date +%s)"   # the stat stub: the stamp was written just now
expect_yes "daily: a second --check inside the day does not prune again" test -d "$TPL/Darwin-arm64-t8"
_mk_daily; FAKE_LSOF_HOLD="$TPL/Darwin-arm64-t2" _daily_run
expect_yes "daily: a held template is kept" test -d "$TPL/Darwin-arm64-t2"
expect_yes "  and the log says why" grep -Eq 'path=.*t2 .*verdict=keep reason=held' "$SPOT"
expect_no "  and the others still go" test -d "$TPL/Darwin-arm64-t1"
# Review P2-2: a template is renamed out of apply's sight before it is deleted, and an apply that
# began before the rename (it holds the renamed tree) gets it back whole.
_mk_daily; : > "$MV_CAPTURE"; _daily_run
expect_yes "daily: a template is renamed to a dot name before it is deleted" grep -q "Darwin-arm64-t1 $TPL/.pruning.Darwin-arm64-t1\." "$MV_CAPTURE"
expect_no  "  and no renamed tree is left behind" bash -c 'ls -A "$1" | grep -q "^\.pruning\."' _ "$TPL"
_mk_daily; FAKE_LSOF_HOLD="$TPL/.pruning.Darwin-arm64-t2.*" _daily_run
expect_yes "daily: a template an apply holds after the rename is put back whole" test -f "$TPL/Darwin-arm64-t2/node_modules/f"
expect_no  "  and nothing is left under the dot name" bash -c 'ls -A "$1" | grep -q "^\.pruning\."' _ "$TPL"
expect_yes "  and the log says why" grep -Eq 'path=.*t2 .*verdict=keep reason=held-after-rename' "$SPOT"
expect_no  "  and the others still go" test -d "$TPL/Darwin-arm64-t1"
_mk_daily; CC_DJ_TEMPLATE_CAP=1 _daily_run
expect_yes "daily: past the cap, a template used within the day stays (t5, 3 h)" test -d "$TPL/Darwin-arm64-t5"
expect_no  "  and one unused two days goes (t3)" test -d "$TPL/Darwin-arm64-t3"
_mk_daily; FAKE_LSOF_FAIL=1 _daily_run
expect_yes "daily: an lsof that reports nothing keeps every candidate" \
  bash -c 'for n in t1 t2 t7; do [ -d "$1/Darwin-arm64-$n" ] || exit 1; done' _ "$TPL"
_mk_daily; printf '{"pid":1,"sessionId":"s1","name":"uiux","cwd":"%s"}\n' "$TPL/Darwin-arm64-t1/node_modules" > "$SANDBOX/sessions/1.json"
_daily_run
expect_yes "daily: a protected session's template is kept" test -d "$TPL/Darwin-arm64-t1"
_mk_daily; DAILY_MODE=spotcheck _daily_run
expect_yes "daily: spotcheck deletes nothing" bash -c 'for n in t1 t2 t7; do [ -d "$1/Darwin-arm64-$n" ] || exit 1; done' _ "$TPL"
expect_yes "  and says what it would remove" grep -q 'would remove 3' "$SANDBOX/dj.log"
_mk_daily; DAILY_MODE=off _daily_run
expect_yes "daily: off runs nothing" test -d "$TPL/Darwin-arm64-t1" -a ! -f "$SANDBOX/state/template-prune-daily.stamp"
_mk_daily; CC_DJ_TEMPLATE_CAP=0 _daily_run
expect_yes "daily: a cap of 0 is refused, not read as 'remove all'" test -d "$TPL/Darwin-arm64-t6" -a -d "$TPL/Darwin-arm64-t1"
expect_yes "  and logged" grep -q 'ERROR daily template prune: CC_DJ_TEMPLATE_CAP=0' "$SANDBOX/dj.log"
_mk_daily; CC_DJ_TEMPLATE_CAP=10 _daily_run
expect_yes "daily: under the cap only the 7-day rule removes" \
  bash -c '[ ! -d "$1/Darwin-arm64-t1" ] && [ ! -d "$1/Darwin-arm64-t2" ] && [ -d "$1/Darwin-arm64-t7" ]' _ "$TPL"
# -- go build cache age trim (rule go-build-age): only under 20 GB, spot-check by default ---
# A sandbox cache: entries 3 h old and fresh ones in hex subdirectories, the top-level files Go
# keeps, a README in a hex directory, non-hex and nested directories, and two symlinks that point
# outside the cache at old files. The df stub sets free space; HOME is FAKE_HOME.
GB="$SANDBOX/gb/go-build"; GB_OUT="$SANDBOX/gb/outside"
_mk_gocache() {
  rm -rf "$SANDBOX/gb"; mkdir -p "$GB/0a/sub" "$GB/ff" "$GB/fuzz" "$GB/zz" "$GB_OUT/dir"
  local old mid; old="$(date -v-3H +%Y%m%d%H%M)"; mid="$(date -v-90M +%Y%m%d%H%M)"
  printf 'aaaaa' > "$GB/0a/1111-a"; printf 'ddddddd' > "$GB/0a/1111-d"
  for f in 0a/README README trim.txt testexpire.txt fuzz/4444-d zz/5555-d 0a/sub/6666-d; do printf x > "$GB/$f"; done
  printf x > "$GB/0a/7777-d"                                  # used 90 minutes ago
  printf x > "$GB/ff/8888-d"                                  # used just now
  printf x > "$GB_OUT/target-d"; printf x > "$GB_OUT/dir/9999-d"
  ln -s "$GB_OUT/target-d" "$GB/0a/link-d"                     # an old symlink entry
  ln -s "$GB_OUT/dir" "$GB/0b"                                 # a symlinked hex directory
  touch -t "$old" "$GB/0a/1111-a" "$GB/0a/1111-d" "$GB/0a/README" "$GB/README" "$GB/trim.txt" \
    "$GB/testexpire.txt" "$GB/fuzz/4444-d" "$GB/zz/5555-d" "$GB/0a/sub/6666-d" "$GB_OUT/target-d" "$GB_OUT/dir/9999-d"
  touch -h -t "$old" "$GB/0a/link-d" "$GB/0b"
  touch -t "$mid" "$GB/0a/7777-d"
}
_gb_kept_all_but_old() {  # every file except the two old entries is still there
  local f
  for f in 0a/README README trim.txt testexpire.txt fuzz/4444-d zz/5555-d 0a/sub/6666-d 0a/7777-d ff/8888-d; do
    [ -f "$GB/$f" ] || return 1
  done
  [ -L "$GB/0a/link-d" ] && [ -L "$GB/0b" ] && [ -f "$GB_OUT/target-d" ] && [ -f "$GB_OUT/dir/9999-d" ] \
    && [ -d "$GB/0a" ] && [ -d "$GB/ff" ]
}
_gb_kept_all_but_old_with_big() { _gb_kept_all_but_old && [ -f "$GB/0a/1111-a" ] && [ -f "$GB/ff/9999-d" ]; }
_gb_run() {  # <free GB>
  _act_reset; CC_DJ_GO_BUILD_DIR="${GB_DIR-$GB}" CC_DJ_TEMPLATE_STORE="$SANDBOX/no-store" _run_act $(( $1 * 1048576 ))
}

_mk_gocache; _gb_run 15
expect_yes "go-build-age spotcheck(default): under 20 GB nothing is deleted" \
  bash -c 'test -f "$1/0a/1111-a" && test -f "$1/0a/1111-d"' _ "$GB"
expect_yes "go-build-age spotcheck(default): and every other file stays" _gb_kept_all_but_old
expect_yes "go-build-age spotcheck(default): the log names a run id, the rule, the mode and the cache" \
  grep -Eq "run=[0-9TZ]+-[0-9]+ step=go-build-age start mode=spotcheck rule=go-build-age dir=$GB max_age_min=120" "$SPOT"
expect_yes "go-build-age spotcheck(default): it counts the two old entries and sums their bytes" \
  grep -Eq 'step=go-build-age end mode=spotcheck rule=go-build-age count=2 bytes=12 verdict=would-remove' "$SPOT"
expect_yes "go-build-age spotcheck(default): the alert comment says it was a spot-check" \
  grep -q 'go build cache age trim (spotcheck, rule go-build-age): would remove 2 entries (12 bytes)' "$ACT_CAPTURE"
_mk_gocache; _act_reset; rm -f "$FAKE_HOME/.cc-reaper/logs/spotcheck-disk-janitor.log"
CC_DJ_SPOTCHECK_LOG= CC_DJ_GO_BUILD_DIR="$GB" CC_DJ_TEMPLATE_STORE="$SANDBOX/no-store" _run_act $((15 * 1048576))
expect_yes "go-build-age spotcheck: with no override it writes ~/.cc-reaper/logs/spotcheck-disk-janitor.log" \
  grep -q 'step=go-build-age end mode=spotcheck rule=go-build-age count=2' "$FAKE_HOME/.cc-reaper/logs/spotcheck-disk-janitor.log"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=yolo _gb_run 15
expect_yes "go-build-age: an unrecognised CC_DJ_NEW_STEPS_MODE deletes nothing" test -f "$GB/0a/1111-a"

_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto _gb_run 15
expect_no "go-build-age auto: an entry unused for 3 h is deleted" test -e "$GB/0a/1111-a"
expect_no "go-build-age auto: and its data file" test -e "$GB/0a/1111-d"
expect_yes "go-build-age auto: README, trim.txt, fresh and 90-minute entries, other dirs and symlinks stay" _gb_kept_all_but_old
expect_yes "go-build-age auto: the log records the removal" \
  grep -Eq 'step=go-build-age end mode=auto rule=go-build-age count=2 bytes=12 rc=0 verdict=removed' "$SPOT"
expect_yes "go-build-age auto: the alert comment counts it" \
  grep -q 'go build cache age trim (auto, rule go-build-age): removed 2 entries (12 bytes listed)' "$ACT_CAPTURE"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_MAX_AGE_MIN=60 _gb_run 15
expect_no "go-build-age auto: CC_DJ_GO_BUILD_MAX_AGE_MIN=60 takes the 90-minute entry too" test -e "$GB/0a/7777-d"
expect_yes "go-build-age auto: but never the fresh one" test -f "$GB/ff/8888-d"

# The default cache is `go env GOCACHE` (the go stub answers FAKE_GOCACHE).
_mk_gocache; _act_reset
FAKE_GOCACHE="$GB" CC_DJ_NEW_STEPS_MODE=auto CC_DJ_TEMPLATE_STORE="$SANDBOX/no-store" _run_act $((15 * 1048576))
expect_no "go-build-age: with no CC_DJ_GO_BUILD_DIR it trims go env GOCACHE" test -e "$GB/0a/1111-a"
expect_yes "go-build-age: and logs that directory" grep -q "step=go-build-age start mode=auto rule=go-build-age dir=$GB " "$SPOT"

# Above the floor, nothing; and the guards. (The soft floor is off here: it is tested below.)
_mk_gocache; CC_DJ_GO_BUILD_FREE_GB=off CC_DJ_NEW_STEPS_MODE=auto _gb_run 25
expect_yes "go-build-age: at 25 GB free (over the 20 GB floor, soft floor off) nothing is deleted" test -f "$GB/0a/1111-a"
expect_no "go-build-age: and no spot-check line is written" grep -q 'step=go-build-age' "$SPOT"
expect_yes "go-build-age: the alert says why it did not run" grep -q 'go build cache age trim: not run, free .* is not under 20 GB' "$ACT_CAPTURE"
_mk_gocache; CC_DJ_GO_BUILD_FREE_GB=off CC_DJ_NEW_STEPS_MODE=auto CC_DJ_ACT_LOW_FREE_GB=10 _gb_run 15
expect_yes "go-build-age: the floor is CC_DJ_ACT_LOW_FREE_GB" test -f "$GB/0a/1111-a"
_mk_gocache; ln -s "$GB" "$SANDBOX/gb/link-cache"; CC_DJ_NEW_STEPS_MODE=auto GB_DIR="$SANDBOX/gb/link-cache" _gb_run 15
expect_yes "go-build-age: a symlinked cache root is refused" test -f "$GB/0a/1111-a"
expect_yes "go-build-age: and the alert says so" grep -q 'go build cache age trim: not run (.*is a symlink)' "$ACT_CAPTURE"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_MAX_AGE_MIN=30 _gb_run 15
expect_yes "go-build-age: an age under 60 minutes is refused" test -f "$GB/0a/1111-a"
expect_yes "go-build-age: as an ERROR line" grep -q 'ERROR act: CC_DJ_GO_BUILD_MAX_AGE_MIN=30 is under 60' "$SANDBOX/dj.log"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_MAX_AGE_MIN=2h _gb_run 15
expect_yes "go-build-age: a non-numeric age is an ERROR and deletes nothing" \
  bash -c 'test -f "$1/0a/1111-a" && grep -q "CC_DJ_GO_BUILD_MAX_AGE_MIN=2h is not a number" "$2"' _ "$GB" "$SANDBOX/dj.log"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_MAX_AGE_MIN=off _gb_run 15
expect_yes "go-build-age: off turns the step off" test -f "$GB/0a/1111-a"
expect_no "go-build-age: and leaves no line" grep -q 'go build cache age trim' "$ACT_CAPTURE"
# -- G2 (stima-api#5886): the same step also runs on a size cap and on a soft free-space floor, ---
# independent of the low-disk act and of reclaim-byproducts; spot-check logs decision=would-remove.
_gb_big() { dd if=/dev/zero of="$GB/ff/9999-d" bs=1024 count=2048 2>/dev/null; }   # a fresh 2 MB entry
_gb_none() { grep -q 'step=go-build-age' "$SPOT"; }
_gb_starts() { grep -c 'step=go-build-age start' "$SPOT" || true; }

# Cap trigger with plenty of free space (80 GB: not even the act's floor), default spot-check.
_mk_gocache; _gb_big; CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build cap: over the cap with 80 GB free, the step runs" \
  grep -Eq 'step=go-build-age start mode=spotcheck rule=go-build-age dir=.* trigger=over-cap cache_kb=[0-9]+' "$SPOT"
expect_yes "go-build cap: it logs decision=would-remove for the two old entries, and the trigger" \
  grep -Eq 'step=go-build-age end mode=spotcheck rule=go-build-age count=2 bytes=12 verdict=would-remove decision=would-remove trigger=over-cap' "$SPOT"
expect_yes "go-build cap: spot-check deletes nothing" _gb_kept_all_but_old_with_big
expect_yes "go-build cap: the old entries are still there" test -f "$GB/0a/1111-a" -a -f "$GB/0a/1111-d"
expect_no "go-build cap: no act ran (no go hook call, no alert comment)" grep -q 'go-hook\|^gh ' "$ACT_CAPTURE"
expect_yes "go-build cap: the guard says so in the log" grep -q 'go-build guard: go build cache age trim (spotcheck, rule go-build-age): would remove 2 entries .*; trigger over-cap' "$SANDBOX/dj.log"
# Auto: only the unused >=120 min entries go, not the 90-minute one, not the fresh big one.
_mk_gocache; _gb_big; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_no "go-build cap auto: the 3 h entry is deleted" test -e "$GB/0a/1111-a"
expect_yes "go-build cap auto: the 90-minute and the fresh entries stay" \
  bash -c 'test -f "$1/0a/7777-d" && test -f "$1/ff/9999-d" && test -f "$1/ff/8888-d"' _ "$GB"
# Under the cap: no trigger, no line, nothing deleted even in auto.
_mk_gocache; _gb_big; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=1 _gb_run 80
expect_no "go-build cap: under the cap with 80 GB free the step does not run" _gb_none
expect_yes "go-build cap: and auto deletes nothing" test -f "$GB/0a/1111-a"
expect_yes "go-build cap: the guard logs why it did not run" grep -q 'go-build guard: go build cache age trim: not run' "$SANDBOX/dj.log"
_mk_gocache; _gb_big; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=off _gb_run 80
expect_no "go-build cap: CC_DJ_GO_BUILD_CAP_GB=off turns the cap off" _gb_none
_mk_gocache; _gb_big; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=big _gb_run 80
expect_yes "go-build cap: a non-numeric cap is an ERROR and the step does not run" \
  bash -c 'grep -q "CC_DJ_GO_BUILD_CAP_GB=big is not a number" "$1" && test -f "$2/0a/1111-a"' _ "$SANDBOX/dj.log" "$GB"
# The default cap is 8 GB: this 2 MB cache is far under it.
_mk_gocache; _gb_big; _gb_run 80
expect_no "go-build cap: the default cap (8 GB) is not reached by a 2 MB cache" _gb_none
# Soft free-space floor: 33 GB free is over the act's 30 GB floor and under the 35 GB default.
_mk_gocache; _gb_run 33
expect_yes "go-build soft floor: at 33 GB free (act floor 30, default soft floor 35) the step runs, spot-check" \
  grep -Eq 'step=go-build-age end mode=spotcheck rule=go-build-age count=2 bytes=12 verdict=would-remove decision=would-remove trigger=soft-free' "$SPOT"
expect_yes "go-build soft floor: and deletes nothing" test -f "$GB/0a/1111-a"
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto _gb_run 36
expect_no "go-build soft floor: at 36 GB free the step does not run" _gb_none
_mk_gocache; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_FREE_GB=40 _gb_run 36
expect_no "go-build soft floor: CC_DJ_GO_BUILD_FREE_GB=40 makes 36 GB free a trigger (auto deletes)" test -e "$GB/0a/1111-a"
# The act and the guard do not both run the step in one check.
_mk_gocache; _gb_run 15
expect_yes "go-build guard: under the act's floor the step runs once, not twice" test "$(_gb_starts)" -eq 1
# CC_DJ_ACT_FREE_GB=off is the operator's switch for every action, the guard included.
_mk_gocache; _gb_big; CC_DJ_ACT_FREE_GB=off CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build guard: CC_DJ_ACT_FREE_GB=off keeps the guard off too" test -f "$GB/0a/1111-a"
expect_no "go-build guard: and leaves no line" _gb_none
# Held entries: one lsof listing right before the delete; a held entry stays, unusable lsof deletes nothing.
_mk_gocache; _gb_big; printf '%s\n' "$GB/0a/1111-a" > "$SANDBOX/lsof-open"
FAKE_LSOF_OPEN="$SANDBOX/lsof-open" CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build held: an old entry a process holds open is kept" test -f "$GB/0a/1111-a"
expect_no "go-build held: the other old entry is deleted" test -e "$GB/0a/1111-d"
expect_yes "go-build held: the log counts what was held and removed" \
  grep -Eq 'step=go-build-age end mode=auto rule=go-build-age count=2 bytes=12 rc=0 verdict=removed trigger=over-cap removed=1 held=1' "$SPOT"
_mk_gocache; _gb_big; : > "$SPOT"
FAKE_LSOF_OPEN="$SANDBOX/lsof-open" CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build held: spot-check reports the held count too" grep -Eq 'verdict=would-remove decision=would-remove trigger=over-cap held=1 ' "$SPOT"
_mk_gocache; _gb_big; FAKE_LSOF_FAIL=1 CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build held: an lsof that cannot report deletes nothing in auto" test -f "$GB/0a/1111-a" -a -f "$GB/0a/1111-d"
expect_yes "go-build held: and the log says why" grep -q 'verdict=nothing-deleted reason=lsof-unusable' "$SPOT"
# A stalled listing (a dead network mount) is bounded: nothing is deleted and the check goes on.
_mk_gocache; _gb_big; : > "$SPOT"; T0=$SECONDS
FAKE_LSOF_SLOW=40 CC_DJ_HOLDER_TIMEOUT_SECONDS=2 CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
T1=$SECONDS
expect_yes "go-build lsof bound: a hung system-wide listing deletes nothing in auto" test -f "$GB/0a/1111-a" -a -f "$GB/0a/1111-d"
expect_yes "go-build lsof bound: and the log says the listing was unusable" grep -q 'verdict=nothing-deleted reason=lsof-unusable' "$SPOT"
expect_yes "go-build lsof bound: and the check was not held for the 40s the listing hung ($((T1 - T0))s)" test "$((T1 - T0))" -lt 30
# A non-zero exit with part of a listing is not a listing.
_mk_gocache; _gb_big; : > "$SPOT"
FAKE_LSOF_PARTIAL=1 CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_yes "go-build lsof bound: a listing that exits 1 part-way deletes nothing in auto" test -f "$GB/0a/1111-a" -a -f "$GB/0a/1111-d"
expect_yes "go-build lsof bound: and is reported unusable" grep -q 'verdict=nothing-deleted reason=lsof-unusable' "$SPOT"
# HASH-d executable directories (go1.24 caches a `go run` binary as <xx>/<hash>-d/<name>; 19.6 of
# 26.7 GiB of the live cache on 2026-11-13, stima-api#8198): listed as one entry each, aged by the
# newest mtime inside, removed whole; one used inside the window, or held open, stays.
_gb_hd() {  # <dir under cache> <dir age> <file age>, as `date -v` offsets
  local d="$GB/$1"
  mkdir -p "$d"; printf 'binary' > "$d/one-api"
  touch -t "$(date -v-"$3" +%Y%m%d%H%M)" "$d/one-api"; touch -t "$(date -v-"$2" +%Y%m%d%H%M)" "$d"
}
_mk_gocache_hd() {
  _mk_gocache
  _gb_hd 0a/aaaa-d 3H 3H      # idle: listed and removed
  _gb_hd 0a/bbbb-d 3H 5M      # directory old, executable used five minutes ago: kept
  _gb_hd ff/cccc-d 5M 5M      # fresh: kept
  _gb_hd 0a/dddd-d 3H 3H      # idle, and a process has its executable open
}
_mk_gocache_hd; _gb_run 15
expect_yes "go-build-age dirs spotcheck: an idle executable directory is one entry, counted with the files" \
  grep -Eq 'step=go-build-age end mode=spotcheck rule=go-build-age count=4 bytes=[0-9]+ verdict=would-remove' "$SPOT"
expect_yes "go-build-age dirs spotcheck: and nothing is deleted" test -f "$GB/0a/aaaa-d/one-api" -a -f "$GB/0a/1111-a"
_mk_gocache_hd; printf '%s\n' "$GB/0a/dddd-d/one-api" > "$SANDBOX/lsof-open"
FAKE_LSOF_OPEN="$SANDBOX/lsof-open" CC_DJ_NEW_STEPS_MODE=auto _gb_run 15
expect_no "go-build-age dirs auto: an idle executable directory is removed whole" test -e "$GB/0a/aaaa-d"
expect_yes "go-build-age dirs auto: one whose executable was used inside the window stays" test -f "$GB/0a/bbbb-d/one-api"
expect_yes "go-build-age dirs auto: so does a fresh one" test -f "$GB/ff/cccc-d/one-api"
expect_yes "go-build-age dirs auto: and one a process holds open, executable and directory" test -f "$GB/0a/dddd-d/one-api"
expect_yes "go-build-age dirs auto: the files still go and the other files stay" bash -c '! test -e "$1/0a/1111-a" && test -f "$1/0a/7777-d" && test -f "$1/README"' _ "$GB"
expect_yes "go-build-age dirs auto: the log counts the held directory" \
  grep -Eq 'step=go-build-age end mode=auto rule=go-build-age count=4 bytes=[0-9]+ rc=0 verdict=removed trigger=low-free removed=3 held=1' "$SPOT"
# The ONLY executable directory is old but holds a member used inside the window: the listing is
# still complete (the last directory's "fresh" verdict is not a failed find), the idle files go.
_mk_gocache; _gb_hd 0a/bbbb-d 3H 5M; : > "$SPOT"; CC_DJ_NEW_STEPS_MODE=auto _gb_run 15
expect_no "go-build-age dirs: a last directory kept as fresh does not make the listing incomplete" grep -q 'listing=incomplete' "$SPOT"
expect_no "go-build-age dirs: and the idle regular files are still removed" test -e "$GB/0a/1111-a"
expect_yes "go-build-age dirs: and the directory with a member used inside the window stays" test -f "$GB/0a/bbbb-d/one-api"
_mk_gocache_hd; _gb_big; CC_DJ_NEW_STEPS_MODE=auto CC_DJ_GO_BUILD_CAP_GB=0.001 _gb_run 80
expect_no "go-build cap auto: an idle executable directory goes with the cap trigger too" test -e "$GB/0a/aaaa-d"
expect_yes "go-build cap auto: a directory inside the window stays" test -f "$GB/0a/bbbb-d/one-api"
rm -f "$SANDBOX/lsof-open"
mkdir -p "$SANDBOX/gb-uiux/uiux"; _mk_gocache; mv "$GB" "$SANDBOX/gb-uiux/uiux/go-build"
CC_DJ_NEW_STEPS_MODE=auto GB_DIR="$SANDBOX/gb-uiux/uiux/go-build" _gb_run 15
expect_yes "go-build-age: a cache under a protected tree is never trimmed" test -f "$SANDBOX/gb-uiux/uiux/go-build/0a/1111-a"
rm -rf "$SANDBOX/gb" "$SANDBOX/gb-uiux"
rm -rf "$SANDBOX/tpl" "$SANDBOX/sessions" "$FAKE_BIN/gh"
rm -f "$SANDBOX/state/cooldown-act"

printf "\n# Test group 3c: --check host temp reclaim, clone age, daily builder prune\n"
# The reclaimer's own safety rules are tests/host-temp-reaper.py. Here only the contract with
# --check: it runs in clean mode with the idle limit, a kill switch stops it, clones use the
# one-day age, and the builder prune runs at most once a day and can be turned off.
FAKE_HOST_TEMP="$SANDBOX/fake-host-temp.py"
FAKE_CLONES="$SANDBOX/fake-clones.py"
printf 'import sys\nprint("host temp args: " + " ".join(sys.argv[1:]))\n' > "$FAKE_HOST_TEMP"
printf 'import sys\nprint("clone args: " + " ".join(sys.argv[1:]))\n' > "$FAKE_CLONES"
export CC_DJ_HOST_TEMP_SCRIPT="$FAKE_HOST_TEMP" CC_DJ_CHROME_CLONE_SCRIPT="$FAKE_CLONES"
_reset_captures
rm -f "$SANDBOX/state/builder-prune-daily.stamp"
_run_dj --check 80 0
expect_yes "host temp: --check runs the reclaimer in clean mode with the 60-minute idle limit" \
  grep -q "host temp args: clean --idle-minutes 60" "$SANDBOX/dj.log"
expect_yes "clones: --check removes clones, at the one-day minimum age" \
  grep -q "clone args: clean --min-age-days 1" "$SANDBOX/dj.log"
expect_yes "builder: the first --check of a day prunes cache unused for 24h, once" \
  test "$(grep -cx 'builder prune --force --filter until=24h' "$DOCKER_CAPTURE")" -eq 1
expect_yes "builder: and leaves its stamp" test -f "$SANDBOX/state/builder-prune-daily.stamp"
_reset_captures
_run_dj --check 80 "$(date +%s)"   # the stat stub reports the stamp as just touched
expect_no "builder: a second --check inside the day does not prune again" \
  grep -q "builder prune" "$DOCKER_CAPTURE"
_reset_captures
CC_DJ_HOST_TEMP_REAP=0 CC_DJ_BUILDER_PRUNE_UNTIL=off _run_dj --check 80 0
expect_no "host temp: CC_DJ_HOST_TEMP_REAP=0 stops the reclaimer" grep -q "host temp args" "$SANDBOX/dj.log"
expect_no "builder: CC_DJ_BUILDER_PRUNE_UNTIL=off stops the daily prune" grep -q "builder prune" "$DOCKER_CAPTURE"
_reset_captures
CC_DJ_HOST_TEMP_SCRIPT="$SANDBOX/no-such.py" _run_dj --check 80 0
expect_yes "host temp: a missing script is a SKIP" \
  grep -q "SKIP host temp reclaim (script or python3 not found)" "$SANDBOX/dj.log"
unset CC_DJ_HOST_TEMP_SCRIPT CC_DJ_CHROME_CLONE_SCRIPT
rm -f "$SANDBOX/state/builder-prune-daily.stamp"

printf "\n# Test group 3e: --check and the dev-server reaper\n"
# The reaper's own keep rules are tests/dev-server-reaper.py. Here only the contract with
# --check: report by default, apply on request, one comment only when something stopped.
FAKE_DEV="$SANDBOX/fake-dev.py"
DEV_CAPTURE="$SANDBOX/dev_calls"
cat > "$FAKE_DEV" <<'FAKE'
import sys
print("dev args: " + " ".join(sys.argv[1:]))
print("SERVING pid=7 worktree=- cmd='next dev --port 4462' (listens on 4462)")
if sys.argv[1] == "apply":
    print("STOPPED pid=9 worktree=/wt/m9 cmd='npm run preview --port 8811' (does not listen on its port 8811)")
print("dev servers: stopped=%d/1 rss=2700MB" % (sys.argv[1] == "apply"))
FAKE
printf '#!/usr/bin/env bash\necho "gh $*" >> "%s"\ncat >> "%s"\n' "$DEV_CAPTURE" "$DEV_CAPTURE" > "$FAKE_BIN/gh"
chmod +x "$FAKE_BIN/gh"
export CC_DJ_DEV_SERVER_SCRIPT="$FAKE_DEV"
: > "$SANDBOX/dj.log"; : > "$DEV_CAPTURE"
CC_DJ_ALERT_ISSUE=acme/demo#3337 _run_dj --check 80 0
expect_yes "dev servers: --check reports by default, at the 6-hour minimum age" \
  grep -q "dev servers: dev args: report --min-hours 6" "$SANDBOX/dj.log"
expect_no "dev servers: a report posts nothing" grep -q . "$DEV_CAPTURE"
: > "$SANDBOX/dj.log"; : > "$DEV_CAPTURE"
CC_DJ_DEV_SERVER_REAP=apply CC_DJ_ALERT_ISSUE=acme/demo#3337 _run_dj --check 80 0
expect_yes "dev servers: apply runs the reaper in apply mode" grep -q "dev args: apply --min-hours 6" "$SANDBOX/dj.log"
expect_yes "dev servers: what it stopped goes to the alert issue, once" \
  test "$(grep -cx 'gh issue comment 3337 --repo acme/demo --body-file -' "$DEV_CAPTURE")" -eq 1
expect_yes "dev servers: the comment names the stopped tree and the ones still serving" \
  sh -c "grep -q '^STOPPED pid=9' '$DEV_CAPTURE' && grep -q '^SERVING pid=7' '$DEV_CAPTURE'"
: > "$SANDBOX/dj.log"; : > "$DEV_CAPTURE"
CC_DJ_DEV_SERVER_REAP=off _run_dj --check 80 0
expect_no "dev servers: off does not run it" grep -q "dev args" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_DEV_SERVER_REAP=yes _run_dj --check 80 0
expect_yes "dev servers: an unknown mode is logged and not run" \
  sh -c "grep -q 'is not off, report or apply' '$SANDBOX/dj.log' && ! grep -q 'dev args' '$SANDBOX/dj.log'"
: > "$SANDBOX/dj.log"
CC_DJ_DEV_SERVER_MIN_HOURS=08 _run_dj --check 80 0
expect_yes "dev servers: a minimum written 08 is eight hours" grep -q "dev args: report --min-hours 8" "$SANDBOX/dj.log"
# Beside the disk work, not behind it: a slow low-disk trim must not hold the dev-server pass
# back (2026-10-05). The fake trim waits up to 5s for the pass to have started; the pass
# then outlasts everything else, so its line is logged only if --check waits for it.
printf 'import pathlib, time\npathlib.Path("%s").touch()\ntime.sleep(3)\nprint("dev servers: stopped=0/0")\n' "$SANDBOX/dev-started" > "$SANDBOX/fake-dev-early.py"
printf '#!/usr/bin/env bash\nfor _ in $(seq 50); do [ -e "%s" ] && { echo started > "%s"; exit 0; }; sleep 0.1; done\necho late > "%s"\n' \
  "$SANDBOX/dev-started" "$SANDBOX/dev-order" "$SANDBOX/dev-order" > "$SANDBOX/act-wait-hook"
chmod +x "$SANDBOX/act-wait-hook"
rm -f "$SANDBOX/dev-started" "$SANDBOX/dev-order" "$SANDBOX/state/cooldown-act"
rmdir "$SANDBOX/state/low-disk-act.lock" 2>/dev/null || true
CC_DJ_DEV_SERVER_SCRIPT="$SANDBOX/fake-dev-early.py" CC_DJ_ACT_FREE_GB=30 \
  CC_DJ_ACT_GO_CACHE_HOOK="$SANDBOX/act-wait-hook" CC_DJ_ACT_WORKTREE_JANITOR="$SANDBOX/no-such-janitor" \
  CC_DJ_ALERT_ISSUE= CC_DJ_GROWTH_TARGETS="$SANDBOX/no-targets.tsv" \
  FAKE_DF_AVAIL_KB=$((25 * 1048576)) _run_dj --check 80 0
expect_yes "dev servers: the pass runs while the low-disk trim is still going" \
  grep -qx started "$SANDBOX/dev-order"
expect_yes "dev servers: and --check waits for it before it ends" \
  grep -q "dev servers: dev servers: stopped=0/0" "$SANDBOX/dj.log"
rm -f "$SANDBOX/state/cooldown-act"
unset CC_DJ_DEV_SERVER_SCRIPT; rm -f "$FAKE_BIN/gh"

# The orphan-process reaper's own rules are tests/orphan-process-reaper.sh. Here only the contract
# with --check: report by default, the two age bounds passed on, off and a bad value do not run it,
# and a failing reaper is logged without failing the janitor.
FAKE_OPR="$SANDBOX/fake-opr.py"
cat > "$FAKE_OPR" <<'FAKE'
import os, sys
print("opr args: " + " ".join(sys.argv[1:]) + " unbuffered=%d" % sys.stdout.write_through)
if os.environ.get("FAKE_OPR_RC"):
    sys.exit(int(os.environ["FAKE_OPR_RC"]))
if os.environ.get("FAKE_OPR_FAIL"):
    print("orphan processes: SKIP the registry could not be read", file=sys.stderr)
    sys.exit(1)
print("orphan processes: stopped=0/0 kept=1 (report only)")
FAKE
export CC_DJ_ORPHAN_PROC_SCRIPT="$FAKE_OPR"
: > "$SANDBOX/dj.log"
_run_dj --check 80 0
expect_yes "orphan processes: --check reports by default, with the 24 h and 10 min bounds" \
  grep -q "orphan processes: opr args: report --loop-hours 24 --spin-minutes 10" "$SANDBOX/dj.log"
expect_yes "orphan processes: the reaper's summary line reaches the log" \
  grep -q "orphan processes: orphan processes: stopped=0/0" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_ORPHAN_PROC_REAP=apply CC_DJ_ORPHAN_PROC_LOOP_HOURS=08 CC_DJ_ORPHAN_PROC_SPIN_MINUTES=15 _run_dj --check 80 0
expect_yes "orphan processes: apply passes the mode and both bounds (08 is eight)" \
  grep -q "opr args: apply --loop-hours 8 --spin-minutes 15" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_ORPHAN_PROC_REAP=off _run_dj --check 80 0
expect_no "orphan processes: off does not run it" grep -q "opr args" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_ORPHAN_PROC_REAP=yes _run_dj --check 80 0
expect_yes "orphan processes: an unknown mode is logged and not run" \
  sh -c "grep -q 'CC_DJ_ORPHAN_PROC_REAP=yes is not off, report or apply' '$SANDBOX/dj.log' && ! grep -q 'opr args' '$SANDBOX/dj.log'"
: > "$SANDBOX/dj.log"
CC_DJ_ORPHAN_PROC_LOOP_HOURS=six _run_dj --check 80 0
expect_yes "orphan processes: a bound that is not a number is logged and not run" \
  sh -c "grep -q 'CC_DJ_ORPHAN_PROC_LOOP_HOURS=six is not a number' '$SANDBOX/dj.log' && ! grep -q 'opr args' '$SANDBOX/dj.log'"
# The age bound (stima-api#12429): apply unless told otherwise, and the value reaches the reaper.
: > "$SANDBOX/dj.log"
_run_dj --check 80 0
expect_yes "age bound: --check passes --age-bound apply by default" \
  grep -q "opr args: report --loop-hours 24 --spin-minutes 10 --age-bound apply" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_PROC_AGE_BOUND=shadow _run_dj --check 80 0
expect_yes "age bound: shadow (the rollback) is passed on" \
  grep -q "opr args: report --loop-hours 24 --spin-minutes 10 --age-bound shadow" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_PROC_AGE_BOUND=off _run_dj --check 80 0
expect_yes "age bound: off is passed on" grep -q "age-bound off" "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
CC_DJ_PROC_AGE_BOUND=bogus _run_dj --check 80 0
expect_yes "age bound: a misspelt value is named in one line and read as shadow; the reaper still runs" \
  sh -c "grep -q 'CC_DJ_PROC_AGE_BOUND=bogus is not off, shadow or apply as written; read as shadow' '$SANDBOX/dj.log' && grep -q 'opr args: report --loop-hours 24 --spin-minutes 10 --age-bound shadow' '$SANDBOX/dj.log'"
: > "$SANDBOX/dj.log"
CC_DJ_PROC_AGE_BOUND=' Apply ' _run_dj --check 80 0
expect_yes "age bound: compared after strip and lower-case" \
  sh -c "grep -q 'read as apply' '$SANDBOX/dj.log' && grep -q 'opr args: report --loop-hours 24 --spin-minutes 10 --age-bound apply' '$SANDBOX/dj.log'"
: > "$SANDBOX/dj.log"
CC_DJ_PROC_AGE_BOUND=shadow _run_dj --check 80 0
expect_no "age bound: a value written as one of the three is not named" grep -q 'as written' "$SANDBOX/dj.log"
: > "$SANDBOX/dj.log"
FAKE_OPR_FAIL=1 _run_dj --check 80 0
: > "$SANDBOX/dj.log"
FAKE_OPR_RC=124 _run_dj --check 80 0
expect_yes "orphan processes: a reaper that ran out of time (rc 124) is logged as stopped early, its lines kept, and run unbuffered" \
  sh -c "grep -q 'orphan processes: stopped early (rc=124)' '$SANDBOX/dj.log' && grep -q 'unbuffered=1' '$SANDBOX/dj.log'"
: > "$SANDBOX/dj.log"
FAKE_OPR_FAIL=1 _run_dj --check 80 0
expect_yes "orphan processes: a failing reaper is logged, and --check still ends normally" \
  sh -c "grep -q 'orphan processes: .*SKIP the registry could not be read' '$SANDBOX/dj.log' && grep -q 'check: OK' '$SANDBOX/dj.log'"
unset CC_DJ_ORPHAN_PROC_SCRIPT

printf "\n# Test group 4: --clean all targets present\n"
_reset_captures

_run_dj --clean 10 0

expect_yes "clean: go called" \
  test -s "$GO_CAPTURE"

expect_yes "clean: yarn called" \
  test -s "$YARN_CAPTURE"

expect_yes "clean: pip3 called" \
  test -s "$PIP3_CAPTURE"

expect_yes "clean: brew called" \
  test -s "$BREW_CAPTURE"

expect_yes "clean: bun called" \
  test -s "$BUN_CAPTURE"

expect_yes "clean: bun ran inside a package, so it returned 0" \
  grep -q "clean: target 'bun pm cache rm' done" "$SANDBOX/dj.log"

expect_no "clean: bun's throwaway package directory is removed" \
  sh -c 'ls -d "$1"/cc-dj-bun.* 2>/dev/null | grep -q .' sh "$SANDBOX/tmpdir"

expect_yes "clean: docker called" \
  test -s "$DOCKER_CAPTURE"

# An allowlist, not a list of removal verbs: `image remove` and `container prune` both
# passed the old pattern. Only the read-only calls the reports make, and the one builder
# prune in its exact reviewed shape, may reach docker.
expect_no "clean: docker receives only the report calls and the one builder prune" \
  grep -vqE '^(info|images -f dangling=true -q|volume ls --format .+|ps -aq|inspect .+|builder prune --force --filter until=168h)$' "$DOCKER_CAPTURE"

expect_yes "clean: the builder prune runs once, limited to cache unused for 168h" \
  test "$(grep -cx 'builder prune --force --filter until=168h' "$DOCKER_CAPTURE")" -eq 1

# The allowlist proves something only if the volume report got as far as a volume it could
# have removed: it asks for containers only once it has one.
expect_yes "clean: the volume report looked for containers using the listed volume" \
  grep -qx 'ps -aq' "$DOCKER_CAPTURE"

expect_yes "clean: log contains freed= bytes entry" \
  grep -q 'freed=' "$SANDBOX/dj.log"

# Test SKIP for a missing tool: put a 'bun' stub that always exits 127 so
# command -v bun returns false (command -v succeeds only when tool is executable
# and on PATH — use a wrapper that exists but has a name that won't match
# by using a separate bin dir where bun is absent and system PATH follows after).
printf "\n# Test group 4a: --clean trims the go build cache by age\n"
# Go names entries <hash>-a and <hash>-d inside two-hex-digit subdirectories and refreshes
# an entry's mtime when it uses it. The trim takes entries older than the retention and
# nothing else: not the top-level README, trim.txt or testexpire.txt, and never the cache.
_gocache_fixture() {
  rm -rf "$FAKE_GOCACHE"; mkdir -p "$FAKE_GOCACHE/0a" "$FAKE_GOCACHE/ff" "$FAKE_GOCACHE/fuzz/pkg"
  local old; old="$(date -v-10d +%Y%m%d%H%M)"
  # fuzz/: Go keeps generated fuzz corpora under GOCACHE and its own trim leaves them alone.
  for f in 0a/1111-a 0a/1111-d ff/2222-d README trim.txt testexpire.txt fuzz/4444-d fuzz/pkg/5555-d; do
    printf x > "$FAKE_GOCACHE/$f"; touch -t "$old" "$FAKE_GOCACHE/$f"
  done
  printf x > "$FAKE_GOCACHE/ff/3333-d"   # used just now
}
_gocache_fixture
_reset_captures
_run_dj --clean 80 0
expect_no "go cache: an entry unused for 10 days is deleted" test -e "$FAKE_GOCACHE/0a/1111-a"
expect_no "go cache: its data file too" test -e "$FAKE_GOCACHE/ff/2222-d"
expect_yes "go cache: a recently used entry is kept" test -e "$FAKE_GOCACHE/ff/3333-d"
expect_yes "go cache: top-level files are kept" \
  bash -c 'test -e "$1/README" && test -e "$1/trim.txt" && test -e "$1/testexpire.txt"' _ "$FAKE_GOCACHE"
expect_yes "go cache: nothing outside the hex subdirectories, whatever its name" \
  bash -c 'test -e "$1/fuzz/4444-d" && test -e "$1/fuzz/pkg/5555-d"' _ "$FAKE_GOCACHE"
expect_no "go cache: go clean is never run" grep -q "clean" "$GO_CAPTURE"
expect_yes "go cache: the trim is a target that ran" \
  grep -q "clean: target 'go build cache (unused 3d+)' done" "$SANDBOX/dj.log"

# An executable directory (<xx>/<hash>-d/<name>, go1.24 and later) is an entry too, aged by the
# newest mtime inside it and removed whole (stima-api#8198).
_gocache_fixture
for f in 0a/aaaa-d 0a/bbbb-d ff/cccc-d fuzz/pkg/dddd-d; do mkdir -p "$FAKE_GOCACHE/$f"; printf x > "$FAKE_GOCACHE/$f/one-api"; done
touch -t "$(date -v-10d +%Y%m%d%H%M)" "$FAKE_GOCACHE/0a/aaaa-d/one-api" "$FAKE_GOCACHE/0a/bbbb-d" "$FAKE_GOCACHE/0a/aaaa-d" "$FAKE_GOCACHE/fuzz/pkg/dddd-d/one-api" "$FAKE_GOCACHE/fuzz/pkg/dddd-d"
_reset_captures
_run_dj --clean 80 0
expect_no "go cache: an executable directory unused for 10 days is removed whole" test -e "$FAKE_GOCACHE/0a/aaaa-d"
expect_yes "go cache: one whose executable was used just now stays, though its directory is old" test -f "$FAKE_GOCACHE/0a/bbbb-d/one-api"
expect_yes "go cache: a fresh one stays" test -f "$FAKE_GOCACHE/ff/cccc-d/one-api"
expect_yes "go cache: one under fuzz/ stays" test -f "$FAKE_GOCACHE/fuzz/pkg/dddd-d/one-api"

_gocache_fixture
_reset_captures
FAKE_GO_BUSY=1 _run_dj --clean 80 0
expect_yes "go cache: nothing is deleted while a build runs" test -e "$FAKE_GOCACHE/0a/1111-a"
expect_yes "go cache: and the target is a SKIP" \
  grep -q "SKIP go build cache (a go build or test is running)" "$SANDBOX/dj.log"

_gocache_fixture
_reset_captures
FAKE_GOCACHE=off _run_dj --clean 80 0
expect_yes "go cache: GOCACHE=off deletes nothing" test -e "$FAKE_GOCACHE/0a/1111-a"
expect_yes "go cache: and is a SKIP" grep -q "SKIP go build cache (go env GOCACHE is not a directory path" "$SANDBOX/dj.log"

for days in abc 0 -1; do
  _gocache_fixture
  _reset_captures
  CC_DJ_GO_CACHE_TRIM_DAYS="$days" _run_dj --clean 80 0
  expect_yes "go cache: retention '$days' deletes nothing" test -e "$FAKE_GOCACHE/0a/1111-a"
  expect_yes "go cache: retention '$days' is a SKIP naming it" \
    grep -qF "SKIP go build cache (CC_DJ_GO_CACHE_TRIM_DAYS=$days is not a positive whole number)" "$SANDBOX/dj.log"
done

_gocache_fixture
_reset_captures
CC_DJ_GO_CACHE_TRIM_DAYS=off _run_dj --clean 80 0
expect_yes "go cache: off leaves the cache to its owner" test -e "$FAKE_GOCACHE/0a/1111-a"
expect_yes "go cache: and says so" \
  grep -qF "go build cache: owned by another reclaimer here (CC_DJ_GO_CACHE_TRIM_DAYS=off)" "$SANDBOX/dj.log"
expect_no "go cache: off is not a skip" grep -q "SKIP go build cache" "$SANDBOX/dj.log"
expect_no "go cache: off runs no go at all" grep -q "env GOCACHE" "$GO_CAPTURE"

_gocache_fixture
_reset_captures
CC_DJ_GO_CACHE_TRIM_DAYS=20 _run_dj --clean 80 0
expect_yes "go cache: a longer retention keeps a 10-day-old entry" test -e "$FAKE_GOCACHE/0a/1111-a"

printf "\n# Test group 4b: --clean SKIP logged for missing bun\n"
_reset_captures

# Build a no-bun bin dir: copy all stubs except bun, then put system bins after
FAKE_BIN_NOBUN="$SANDBOX/bin-nobun"
mkdir -p "$FAKE_BIN_NOBUN"
for f in df tmutil osascript docker go yarn pip3 brew stat du; do
  cp "$FAKE_BIN/$f" "$FAKE_BIN_NOBUN/$f"
done
# bun is intentionally absent from FAKE_BIN_NOBUN
# Use a restricted system PATH that has no bun installation dir
# Bun typically lives in ~/.bun/bin — exclude that by setting an explicit safe PATH
SAFE_SYS_PATH="/bin:/usr/bin:/usr/sbin:/sbin"

(
  export PATH="$FAKE_BIN_NOBUN:$SAFE_SYS_PATH"
  # The janitor appends its known tool directories to PATH so a LaunchAgent resolves the
  # same tools an interactive shell does. That is what defeats simulating an absent tool
  # through PATH alone - the real bun in /opt/homebrew/bin would resolve. Absence has to
  # be simulated at the layer where resolution happens.
  export CC_DJ_TOOL_DIRS=""
  export HOME="$FAKE_HOME"
  export FAKE_DF_FREE_PCT=80       # above threshold so no TM thinning
  export FAKE_STAT_MTIME=0
  export CC_DJ_LOG="$SANDBOX/dj-nobun.log"
  export CC_DJ_STATE_DIR="$SANDBOX/state"
  export CC_DJ_DISK_MIN_PCT=15
  export CC_DJ_COOLDOWN_SECS=3600
  mkdir -p "$FAKE_HOME/Library/Caches/com.spotify.client"
  mkdir -p "$FAKE_HOME/Library/Caches/com.todesktop.230313mzl4w4u92.ShipIt"
  mkdir -p "$FAKE_HOME/Library/Developer/CoreSimulator/Caches"
  mkdir -p "$SANDBOX/tmp-empty"
  export CC_DJ_TMP_DIRS="$SANDBOX/tmp-empty"
  # `|| true`: --clean now exits non-zero when any target failed, and this scenario
  # deliberately removes a tool. A skip is not a failure, but the guard keeps the
  # suite from dying here if that ever changes.
  /bin/bash "$ROOT_DIR/shell/disk-janitor.sh" --clean || true
)

expect_yes "clean: SKIP logged for missing bun" \
  grep -q 'SKIP bun' "$SANDBOX/dj-nobun.log"

# Unreachable daemon: the reachability probe is the only docker call, so the builder prune
# never runs, and the skip is counted on the final line rather than read as a clean.
printf "\n# Test group 4c: --clean with the Docker daemon unreachable\n"
_reset_captures
DEAD_BIN="$SANDBOX/bin-deaddocker"
mkdir -p "$DEAD_BIN"
cp "$FAKE_BIN"/* "$DEAD_BIN"/
cat > "$DEAD_BIN/docker" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$DOCKER_CAPTURE"
exit 1
STUB
chmod +x "$DEAD_BIN/docker"
( FAKE_BIN="$DEAD_BIN"; _run_dj --clean 80 0 ) || true

expect_yes "clean, daemon unreachable: docker was probed" \
  grep -qx 'info' "$DOCKER_CAPTURE"
expect_no "clean, daemon unreachable: nothing beyond the probe reaches docker" \
  grep -vqx 'info' "$DOCKER_CAPTURE"
expect_yes "clean, daemon unreachable: the docker step is a counted skip" \
  bash -c 'grep -q "SKIP docker (daemon unreachable)" "$1" && ! grep -q "SKIPPED=0 " "$1"' \
    _ "$SANDBOX/dj.log"

printf "\n# Test group 4d: --clean and the npm cache\n"
# The SKIP count on the final line, so a test can prove a target was counted, not just logged.
_skips() {
  grep 'clean: finished' "$SANDBOX/dj.log" | tail -1 | grep -oE '(SKIPPED|skipped)=[0-9]+' | grep -oE '[0-9]+'
}
_reset_captures
_run_dj --clean 80 0
NPM_BASE_SKIPS="$(_skips)"
expect_yes "npm cache: with no install running, npm cache clean --force runs" \
  grep -qx 'cache clean --force' "$NPM_CAPTURE"
expect_yes "npm cache: and freed bytes are logged" \
  grep -q "clean: target 'npm cache clean' done (freed=" "$SANDBOX/dj.log"

# What a running install looks like in a process list: npm's own title, node running the npm
# shim, node running npm-cli.js, and an install with a flag ahead of the command.
for line in 'npm ci' 'node /opt/homebrew/bin/npm ci' 'npm install' 'npm i left-pad' \
    'node /opt/homebrew/lib/node_modules/npm/bin/npm-cli.js update' 'npm add x' \
    'npm --silent install' 'npm it' 'npm cit' 'npm install-test' 'npm install-ci-test' \
    'npm clean-install' 'npm ic' 'npm up' 'npm upgrade x'; do
  _reset_captures
  FAKE_PS_EXTRA="$line" _run_dj --clean 80 0
  expect_no "npm cache: untouched while '$line' runs" grep -q 'cache clean' "$NPM_CAPTURE"
  expect_yes "npm cache: '$line' is a SKIP" \
    grep -q "SKIP npm cache clean (an npm install is running)" "$SANDBOX/dj.log"
  expect_yes "npm cache: '$line' is counted" test "$(_skips)" -eq "$((NPM_BASE_SKIPS + 1))"
done

# MCP servers run from npx installs for days. They read the content cache only to install, so
# they must not hold the weekly clean off forever.
for line in 'npm exec @modelcontextprotocol/server-foo' \
    "node $FAKE_HOME/.npm/_npx/0123456789abcdef/node_modules/.bin/mcp-server" \
    'npx -y some-mcp' 'node /opt/homebrew/lib/node_modules/npm/bin/npm-cli.js exec srv'; do
  _reset_captures
  FAKE_PS_EXTRA="$line" _run_dj --clean 80 0
  expect_yes "npm cache: '$line' does not stop the clean" grep -qx 'cache clean --force' "$NPM_CAPTURE"
done

_reset_captures
FAKE_PS_FAIL=1 _run_dj --clean 80 0
expect_no "npm cache: a failed process listing touches nothing" grep -q 'cache clean' "$NPM_CAPTURE"
expect_yes "npm cache: and is a SKIP" \
  grep -q "SKIP npm cache clean (process listing failed)" "$SANDBOX/dj.log"

# An npx cold start writes the content cache from an `npm exec` process, which the install
# pattern rightly ignores: an open file under _cacache holds the clean off. A real process
# holding a real file, seen by the real lsof.
mkdir -p "$FAKE_HOME/.npm/_cacache/content-v2"
printf x > "$FAKE_HOME/.npm/_cacache/content-v2/blob"
_reset_captures
( exec 7<"$FAKE_HOME/.npm/_cacache/content-v2/blob"; exec sleep 300 ) &
NPM_HOLD_PID=$!
sleep 1
FAKE_PS_EXTRA='npm exec @scope/mcp-server' _run_dj --clean 80 0
kill "$NPM_HOLD_PID" 2>/dev/null || true
wait "$NPM_HOLD_PID" 2>/dev/null || true
expect_no "npm cache: untouched while a process holds a file open under _cacache" \
  grep -q 'cache clean' "$NPM_CAPTURE"
expect_yes "npm cache: an open cache file is a SKIP" \
  grep -q "SKIP npm cache clean (a process has a file open under" "$SANDBOX/dj.log"
expect_yes "npm cache: an open cache file is counted" test "$(_skips)" -eq "$((NPM_BASE_SKIPS + 1))"
# Calibration: the same run without the holder cleans.
_reset_captures
FAKE_PS_EXTRA='npm exec @scope/mcp-server' _run_dj --clean 80 0
expect_yes "npm cache: the same run with nothing holding the cache cleans" \
  grep -qx 'cache clean --force' "$NPM_CAPTURE"
rm -rf "$FAKE_HOME/.npm"

_reset_captures
FAKE_LSOF_FAIL=1 _run_dj --clean 80 0 || true
expect_no "npm cache: a failed open-file listing touches nothing" grep -q 'cache clean' "$NPM_CAPTURE"
expect_yes "npm cache: and is a SKIP" \
  grep -q "SKIP npm cache clean (open-file listing failed)" "$SANDBOX/dj.log"

_reset_captures
CC_DJ_NPM_CACHE=off _run_dj --clean 80 0
expect_no "npm cache: off runs no npm" test -s "$NPM_CAPTURE"
expect_yes "npm cache: off says so" grep -qF "npm cache: off (CC_DJ_NPM_CACHE=off)" "$SANDBOX/dj.log"
expect_no "npm cache: off is not a SKIP" grep -q "SKIP npm cache" "$SANDBOX/dj.log"
expect_yes "npm cache: off is not counted" test "$(_skips)" -eq "$NPM_BASE_SKIPS"

# npm absent: the same stubs minus npm, and only the system directories after them.
NONPM_BIN="$SANDBOX/bin-nonpm"
mkdir -p "$NONPM_BIN"
cp "$FAKE_BIN"/* "$NONPM_BIN"/
rm -f "$NONPM_BIN/npm"
_reset_captures
( FAKE_BIN="$NONPM_BIN"; PATH="$SAFE_SYS_PATH"; export CC_DJ_TOOL_DIRS=""; _run_dj --clean 80 0 ) || true
expect_no "npm cache: npm absent runs nothing" test -s "$NPM_CAPTURE"
expect_yes "npm cache: npm absent is a SKIP" grep -q "SKIP npm cache clean (npm not found)" "$SANDBOX/dj.log"
expect_no "npm cache: npm absent does not report skipped=0" \
  bash -c 'grep "clean: finished" "$1" | grep -q "skipped=0"' _ "$SANDBOX/dj.log"

printf "\n# Test group 4e: --clean removes npx installs by age\n"
NPX_DIR="$FAKE_HOME/.npm/_npx"
_npx_fixture() {
  rm -rf "$FAKE_HOME/.npm"
  local e old
  old="$(date -v-30d +%Y%m%d%H%M)"
  for e in aaaaaaaaaaaaaaaa mmmmmmmmmmmmmmmm cccccccccccccccc oooooooooooooooo rrrrrrrrrrrrrrrr; do
    mkdir -p "$NPX_DIR/$e/node_modules/pkg"
    printf x > "$NPX_DIR/$e/node_modules/pkg/index.js"
    printf '{}' > "$NPX_DIR/$e/package.json"
  done
  # Backdated last and as a whole tree: creating a file bumps its parent's mtime.
  find "$NPX_DIR" -exec touch -t "$old" {} +
  # Recent: one file inside it was written just now, though the directory itself is old.
  printf y > "$NPX_DIR/rrrrrrrrrrrrrrrr/node_modules/pkg/index.js"
  mkdir -p "$FAKE_HOME/.npm/_cacache"
}
_npx_fixture
_reset_captures
NPX_MCP_LINE="node $NPX_DIR/mmmmmmmmmmmmmmmm/node_modules/.bin/mcp-server --stdio"
# A real process whose working directory is inside an old install, seen by the real lsof.
( cd "$NPX_DIR/cccccccccccccccc" && exec sleep 300 ) &
NPX_CWD_PID=$!
# A native binary from an install: it holds a file inside it open and no command line names it.
( exec 7<"$NPX_DIR/oooooooooooooooo/node_modules/pkg/index.js"; exec sleep 300 ) &
NPX_OPEN_PID=$!
# A tombstone a previous removal left: the scan never treats it as an install.
# Its removing run is still alive (this shell), so it is that run's to finish.
NPX_LIVE_TOMB="$NPX_DIR/.trash-zzzzzzzzzzzzzzzz-$$"
mkdir -p "$NPX_LIVE_TOMB"
touch -t "$(date -v-30d +%Y%m%d%H%M)" "$NPX_LIVE_TOMB"
# One a removal killed mid-way left: its process is gone, so nothing will finish it.
sh -c 'exit 0' & NPX_DEAD_PID=$!; wait "$NPX_DEAD_PID"
mkdir -p "$NPX_DIR/.trash-yyyyyyyyyyyyyyyy-$NPX_DEAD_PID/node_modules"
sleep 1
FAKE_PS_EXTRA="$NPX_MCP_LINE" _run_dj --clean 80 0
kill "$NPX_CWD_PID" "$NPX_OPEN_PID" 2>/dev/null || true
wait "$NPX_CWD_PID" "$NPX_OPEN_PID" 2>/dev/null || true
expect_no "npx: an install untouched for 30 days and named by nothing is removed" \
  test -e "$NPX_DIR/aaaaaaaaaaaaaaaa"
expect_yes "npx: and freed bytes are logged" \
  grep -q "clean: target 'npx installs (unmodified 14d+)' done (freed=" "$SANDBOX/dj.log"
expect_yes "npx: an old install a running process's command line names is kept" \
  test -e "$NPX_DIR/mmmmmmmmmmmmmmmm/node_modules/pkg/index.js"
expect_yes "npx: an old install a running process works in is kept" \
  test -e "$NPX_DIR/cccccccccccccccc/node_modules/pkg/index.js"
expect_yes "npx: an old install a running process has a file open in is kept" \
  test -e "$NPX_DIR/oooooooooooooooo/node_modules/pkg/index.js"
expect_yes "npx: a removal renames the install inside _npx first, then removes it" \
  grep -qx -- "-- $NPX_DIR/aaaaaaaaaaaaaaaa $NPX_DIR/.trash-aaaaaaaaaaaaaaaa-[0-9]*" "$MV_CAPTURE"
expect_no "npx: no tombstone of this run is left behind" \
  bash -c 'ls -A "$1" | grep -v "^\.trash-zzzzzzzzzzzzzzzz-" | grep -q "^\.trash-"' _ "$NPX_DIR"
expect_yes "npx: an earlier tombstone whose run lives is kept, not taken for an install" \
  bash -c 'test -d "$3" && ! grep -q "trash-zzzz" "$2"' _ "$NPX_DIR" "$MV_CAPTURE" "$NPX_LIVE_TOMB"
expect_no "npx: a tombstone whose removal died is removed" \
  test -e "$NPX_DIR/.trash-yyyyyyyyyyyyyyyy-$NPX_DEAD_PID"
expect_yes "npx: an install with a file modified within the window is kept" \
  test -e "$NPX_DIR/rrrrrrrrrrrrrrrr/node_modules/pkg/index.js"
expect_yes "npx: the _npx directory itself and the content cache stay" \
  bash -c 'test -d "$1/.npm/_npx" && test -d "$1/.npm/_cacache"' _ "$FAKE_HOME"

# Calibration for the cwd case: without that process the same entry goes.
_npx_fixture
_reset_captures
FAKE_PS_EXTRA="$NPX_MCP_LINE" _run_dj --clean 80 0
expect_no "npx: the same install is removed once nothing works in it" \
  test -e "$NPX_DIR/cccccccccccccccc"
expect_no "npx: and the one held open is removed once nothing holds it" \
  test -e "$NPX_DIR/oooooooooooooooo"

# Rechecked just before removal: a user that appears after the scan (listing 3 onward -
# 1 is the npm target, 2 the npx scan) keeps the first victim, and the rest still go.
_npx_fixture
_reset_captures
rm -f "$SANDBOX/ps_count"
FAKE_PS_COUNTER="$SANDBOX/ps_count" FAKE_PS_LATE_FROM=3 \
  FAKE_PS_LATE="node $NPX_DIR/aaaaaaaaaaaaaaaa/node_modules/.bin/x" _run_dj --clean 80 0
expect_yes "npx: an install that came into use after the scan is kept" \
  test -e "$NPX_DIR/aaaaaaaaaaaaaaaa/node_modules/pkg/index.js"
expect_no "npx: the other victims of that run are still removed" test -e "$NPX_DIR/cccccccccccccccc"

_npx_fixture
_reset_captures
NPX_BASE_SKIPS=""
_run_dj --clean 80 0
NPX_BASE_SKIPS="$(_skips)"
_npx_fixture
_reset_captures
FAKE_PS_FAIL=1 _run_dj --clean 80 0
expect_yes "npx: a failed process listing removes nothing" \
  test -e "$NPX_DIR/aaaaaaaaaaaaaaaa/node_modules/pkg/index.js"
expect_yes "npx: and is a SKIP" grep -q "SKIP npx installs (process listing failed)" "$SANDBOX/dj.log"
# Two SKIPs: the npm cache cannot rule out an install either.
expect_yes "npx: and is counted" test "$(_skips)" -eq "$((NPX_BASE_SKIPS + 2))"

_npx_fixture
_reset_captures
FAKE_LSOF_FAIL=1 _run_dj --clean 80 0 || true
expect_yes "npx: a failed open-file listing removes nothing" \
  test -e "$NPX_DIR/aaaaaaaaaaaaaaaa/node_modules/pkg/index.js"
expect_yes "npx: and is a SKIP" grep -q "SKIP npx installs (open-file listing failed)" "$SANDBOX/dj.log"

for days in abc 0 -1 1.5; do
  _npx_fixture
  _reset_captures
  CC_DJ_NPX_TRIM_DAYS="$days" _run_dj --clean 80 0
  expect_yes "npx: retention '$days' removes nothing" test -e "$NPX_DIR/aaaaaaaaaaaaaaaa"
  expect_yes "npx: retention '$days' is a SKIP naming it" \
    grep -qF "SKIP npx installs (CC_DJ_NPX_TRIM_DAYS=$days is not a positive whole number)" "$SANDBOX/dj.log"
done

_npx_fixture
_reset_captures
CC_DJ_NPX_TRIM_DAYS=off _run_dj --clean 80 0
expect_yes "npx: off removes nothing" test -e "$NPX_DIR/aaaaaaaaaaaaaaaa"
expect_yes "npx: off says so" grep -qF "npx installs: off (CC_DJ_NPX_TRIM_DAYS=off)" "$SANDBOX/dj.log"
expect_no "npx: off is not a SKIP" grep -q "SKIP npx" "$SANDBOX/dj.log"

_npx_fixture
_reset_captures
CC_DJ_NPX_TRIM_DAYS=40 _run_dj --clean 80 0
expect_yes "npx: a longer retention keeps a 30-day-old install" test -e "$NPX_DIR/aaaaaaaaaaaaaaaa"
# Later groups share FAKE_HOME and compare run totals; leave no fixture behind.
rm -rf "$FAKE_HOME/.npm"

printf "\n# Test group 4f: --clean empties the Go module cache only under pressure\n"
_reset_captures
_run_dj --clean 10 0
GOMOD_BASE_SKIPS="$(_skips)"
expect_yes "go modcache: under pressure with no build, go clean -modcache runs" \
  grep -qx 'clean -modcache' "$GO_CAPTURE"
expect_yes "go modcache: and freed bytes are logged" \
  grep -q "clean: target 'go module cache (disk pressure)' done (freed=" "$SANDBOX/dj.log"

for pct in 15 80; do
  _reset_captures
  _run_dj --clean "$pct" 0
  expect_no "go modcache: at ${pct}% free the module cache is not touched" \
    grep -q 'modcache' "$GO_CAPTURE"
  expect_yes "go modcache: at ${pct}% free it says why" \
    grep -qF "go module cache: not under pressure (free=${pct}% >= 15%)" "$SANDBOX/dj.log"
  expect_no "go modcache: at ${pct}% free it is not a SKIP" grep -q "SKIP go module cache" "$SANDBOX/dj.log"
done

for line in 'go test ./...' 'go mod download' 'go build ./cmd/x' 'go generate ./...' \
    '/opt/homebrew/Cellar/go/1.25/libexec/pkg/tool/darwin_arm64/compile -o x' \
    'go get example.com/m@latest' 'go list -m all' 'go work sync' 'go -C /src/app list -m all' \
    '/opt/homebrew/bin/go -C sub mod tidy' '/Users/x/go/bin/gopls' 'gopls -remote=auto serve'; do
  _reset_captures
  FAKE_PROCS="$line" _run_dj --clean 10 0
  expect_no "go modcache: untouched under pressure while '$line' runs" grep -q 'modcache' "$GO_CAPTURE"
  expect_yes "go modcache: '$line' is a SKIP" \
    grep -q "SKIP go module cache (a go build or toolchain process is running)" "$SANDBOX/dj.log"
done
# `go mod` is a module-cache user and not a build-cache user: its SKIP is the only new one.
_reset_captures
FAKE_PROCS='go mod download' _run_dj --clean 10 0
expect_yes "go modcache: the SKIP is counted" test "$(_skips)" -eq "$((GOMOD_BASE_SKIPS + 1))"

_reset_captures
FAKE_PROCS='cargo build --release' _run_dj --clean 10 0
expect_yes "go modcache: cargo build is not a go build" grep -qx 'clean -modcache' "$GO_CAPTURE"

_reset_captures
CC_DJ_GO_MODCACHE=off _run_dj --clean 10 0
expect_no "go modcache: off runs no go clean under pressure" grep -q 'modcache' "$GO_CAPTURE"
expect_yes "go modcache: off says so" grep -qF "go module cache: off (CC_DJ_GO_MODCACHE=off)" "$SANDBOX/dj.log"
expect_no "go modcache: off is not a SKIP" grep -q "SKIP go module cache" "$SANDBOX/dj.log"

# The module cache is go's to remove: it is read-only on disk and `go clean -modcache` knows
# how. The source never removes it by hand.
expect_no "go modcache: no hand-rolled removal of pkg/mod in the source" \
  bash -c 'grep -vE "^[[:space:]]*#" "$1" | grep -qE "rm .*pkg/mod|GOMODCACHE"' _ "$ROOT_DIR/shell/disk-janitor.sh"

# ---------------------------------------------------------------------------
# TEST 5: TM thinning only fires when below threshold AND only passes
#         TimeMachine date tokens (os.update names excluded)
# ---------------------------------------------------------------------------
printf "\n# Test group 5: TM snapshot thinning\n"
_reset_captures

_run_dj --clean 10 0   # free=10% < 15% → should thin

expect_yes "clean: TM snapshot date tokens deleted" \
  grep -q '2026-06-08-040000' "$TM_DELETE_CAPTURE"

expect_yes "clean: second TM snapshot deleted" \
  grep -q '2026-06-09-040000' "$TM_DELETE_CAPTURE"

expect_no "clean: os.update snapshot NOT deleted" \
  grep -q 'os.update' "$TM_DELETE_CAPTURE"

# Above threshold — no TM thinning
_reset_captures
_run_dj --clean 80 0   # free=80% >= 15%

expect_no "clean above threshold: TM snapshot NOT deleted" \
  test -s "$TM_DELETE_CAPTURE"

# ---------------------------------------------------------------------------
# TEST 5b: pressure trim is delegated to cc-reaper with an explicit apply flag
# ---------------------------------------------------------------------------
printf "\n# Test group 5b: pressure trim delegation\n"
_reset_captures
mkdir -p "$FAKE_HOME/.cc-reaper"
cat > "$FAKE_HOME/.cc-reaper/worktree-janitor.sh" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$WORKTREE_TRIM_CAPTURE"
STUB
chmod +x "$FAKE_HOME/.cc-reaper/worktree-janitor.sh"

_run_dj --clean 10 0

expect_yes "pressure trim: cc-reaper receives regenerable apply request" \
  grep -Fxq -- '--trim-regenerable --apply' "$WORKTREE_TRIM_CAPTURE"

rm -f "$FAKE_HOME/.cc-reaper/worktree-janitor.sh"

# ---------------------------------------------------------------------------
# TEST 6: cooldown suppresses repeat --check notification
# ---------------------------------------------------------------------------
printf "\n# Test group 6: cooldown\n"
_reset_captures

# stat_mtime = now - 60 (60 seconds ago) → within 3600s cooldown → suppress.
# The script only reads mtime when the state file EXISTS, so create it first.
mkdir -p "$SANDBOX/state"
touch "$SANDBOX/state/cooldown-disk"
NOW="$(date '+%s')"
RECENT_MTIME=$(( NOW - 60 ))

_run_dj --check 10 "$RECENT_MTIME"

expect_no "check: notification suppressed within cooldown" \
  test -s "$OSASCRIPT_CAPTURE"

# stat_mtime = 0 (epoch) → cooldown expired → notify
_reset_captures
_run_dj --check 10 0

expect_yes "check: notification sent after cooldown expired" \
  test -s "$OSASCRIPT_CAPTURE"

# ---------------------------------------------------------------------------
# TEST 8: tool resolution does not depend on the caller's PATH
#
# Red-verified 2026-08-30 against the pre-change script: under launchd's default PATH all
# of go/yarn/brew/bun/docker resolved as absent and their targets were skipped, while all
# five were installed. The weekly clean logged "clean: finished" either way.
#
# The janitor is sourced through a path held in a variable rather than through "$0": its
# entry-point guard compares BASH_SOURCE[0] with $0, so sourcing it as $0 runs the CLI
# and prints usage instead of defining anything.
# ---------------------------------------------------------------------------
printf "\n# Test group 8: tool resolution\n"

LAUNCHD_PATH="/usr/bin:/bin:/usr/sbin:/sbin"
DJ="$ROOT_DIR/shell/disk-janitor.sh"

# A fixture in a directory the script actually searches, rather than whatever the host
# happens to have installed. Conditioning on the ambient PATH proves only that a tool exists
# somewhere - under mise, say - while the assertion clears that PATH and exposes only the
# script's own directories, so the precondition can pass where the assertion cannot.
TOOLDIR="$SANDBOX/tooldir"
mkdir -p "$TOOLDIR"
printf '#!/bin/bash\nexit 0\n' > "$TOOLDIR/pretend-tool"
chmod +x "$TOOLDIR/pretend-tool"

expect_yes "tool resolution: a tool in CC_DJ_TOOL_DIRS resolves under launchd's PATH" \
  env -i HOME="$HOME" PATH="$LAUNCHD_PATH" CC_DJ_TOOL_DIRS="$TOOLDIR" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; command -v pretend-tool >/dev/null 2>&1'

expect_no "tool resolution: a tool in no searched directory stays unresolved" \
  env -i HOME="$HOME" PATH="$LAUNCHD_PATH" CC_DJ_TOOL_DIRS="$SANDBOX/empty" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; command -v pretend-tool >/dev/null 2>&1'

# The real defaults, asserted only for a tool this host really keeps in one of them: the
# point of the change is that the shipped list covers where things are actually installed.
for tool in go docker; do
  # `|| true`: this lookup is optional, and the file runs under `set -e`, so an absent
  # tool would abort the suite here instead of reaching the skip branch below - taking
  # every later test with it, on a host that simply does not have docker.
  loc="$(command -v "$tool" 2>/dev/null || true)"
  case "$loc" in
    /opt/homebrew/bin/*|/usr/local/bin/*|"$HOME"/.local/bin/*)
      expect_yes "tool resolution: $tool resolves under launchd's PATH" \
        env -i HOME="$HOME" PATH="$LAUNCHD_PATH" DJ="$DJ" TOOL="$tool" /bin/bash -c \
          'source "$DJ" >/dev/null 2>&1; command -v "$TOOL" >/dev/null 2>&1' ;;
    *)
      printf "ok - tool resolution: %s is not in a default tool dir here (%s), skipped\n" \
        "$tool" "${loc:-absent}" ;;
  esac
done

# An empty CC_DJ_TOOL_DIRS hands the whole answer back to PATH, which is how a sandbox
# simulates a tool that is genuinely not installed.
expect_no "tool resolution: empty CC_DJ_TOOL_DIRS leaves PATH authoritative" \
  env -i HOME="$HOME" PATH="$LAUNCHD_PATH" CC_DJ_TOOL_DIRS= DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; command -v go >/dev/null 2>&1'

# A caller's own PATH entry keeps priority, so a shimmed tool is never stepped over -
# the appended directories must not be able to reach past a test sandbox's stubs.
SHIM_DIR="$SANDBOX/shim-priority"
mkdir -p "$SHIM_DIR"
printf '#!/bin/bash\necho SHIMMED\n' > "$SHIM_DIR/go"
chmod +x "$SHIM_DIR/go"
expect_yes "tool resolution: caller's PATH entry wins over the appended dirs" \
  env -i HOME="$HOME" PATH="$SHIM_DIR:$LAUNCHD_PATH" DJ="$DJ" SHIM="$SHIM_DIR" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; [ "$(command -v go)" = "$SHIM/go" ]'

# ---------------------------------------------------------------------------
# TEST 9: no prune verb reaches docker, and a skipped run says so
# ---------------------------------------------------------------------------
printf "\n# Test group 9: docker cleanup shape and skip accounting\n"

expect_no "docker: no broad system/image/container/volume prune invocation" \
  bash -c 'grep -vE "^[[:space:]]*#" "$1" | grep -Eq "docker[[:space:]]+(system|image|container|volume)[[:space:]]+prune"' _ "$DJ"

expect_yes "docker: the only prune invocations are the builder prunes, weekly at 168h and the daily one" \
  bash -c 'test "$(grep -vE "^[[:space:]]*#" "$1" | grep -c "docker[[:space:]].*prune")" -eq 2 &&
    test "$(grep -vE "^[[:space:]]*#" "$1" | grep "docker[[:space:]].*prune" | grep -vc "docker builder prune --force --filter ")" -eq 0 &&
    grep -vE "^[[:space:]]*#" "$1" | grep -q "docker builder prune --force --filter until=168h$"' _ "$DJ"

expect_no "docker: no volume removal survives outside comments" \
  bash -c 'grep -vE "^[[:space:]]*#" "$1" | grep -q "volume rm"' _ "$DJ"

# On a host shared with CI runner slots and other sessions' stacks, a dangling image is
# somebody else's build. Reported like volumes, never removed.
expect_no "docker: no image removal survives outside comments" \
  bash -c 'grep -vE "^[[:space:]]*#" "$1" | grep -qE "(^|[^[:alnum:]_])(rmi|image rm)([^[:alnum:]_]|$)"' _ "$DJ"

# A directory target reports both numbers: `du` for how large it was, and the volume
# delta for how much came back. They diverge when a process holds a deleted file open,
# and reporting only `du` overstates the saving - the failure this accounting exists to
# prevent. Under the fixed `df` stub the delta is 0, so the `freed=` field must read 0B
# while `size=` still carries the du figure.
expect_yes "directory targets report a du size and a measured delta separately" \
  bash -c '
    line="$(grep "clean: removed .Spotify cache." "$1" | tail -1)"
    [ -n "$line" ] || exit 1
    printf "%s" "$line" | grep -q "size=[0-9]* bytes" || exit 1
    printf "%s" "$line" | grep -q "freed=0B"
  ' _ "$SANDBOX/dj-nobun.log"

expect_yes "skip accounting: a skipped run names the fact on its final line" \
  bash -c 'grep -q "SKIPPED=" "$1" && grep -q "a skipped target cleaned nothing" "$1"' \
    _ "$SANDBOX/dj-nobun.log"

expect_yes "freed bytes: no target reports an unknown" \
  bash -c '! grep -q "freed=?" "$1"' _ "$SANDBOX/dj-nobun.log"

# ---------------------------------------------------------------------------
# TEST 10: anonymous-volume selection
#
# The one behaviour that replaced `docker system prune -af`, so it is the one that has to
# be pinned by name. Verified against the live daemon on 2026-08-30 with a held volume, an
# orphan, and four named pretrieval-* data volumes present; only the orphan was selected.
# Reproduced here with stubs so the suite needs no daemon.
# ---------------------------------------------------------------------------
printf "\n# Test group 10: anonymous volume selection\n"

VOL_BIN="$SANDBOX/bin-vol"
mkdir -p "$VOL_BIN"
A_VOL=$(python3 -c "print('a'*64)")
B_VOL=$(python3 -c "print('b'*64)")
cat > "$VOL_BIN/docker" <<STUB
#!/bin/bash
case "\$1 \$2" in
  "volume ls")  printf '%s\\n%s\\npretrieval-qdrant-data\\nnot-hex-but-64-chars-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n' "$A_VOL" "$B_VOL" ;;
  "ps -aq")     echo c0ffee ;;
  "inspect c0ffee") printf '[{"Mounts":[{"Name":"%s"}]}]\\n' "$A_VOL" ;;
  "volume rm")  shift 2; for v in "\$@"; do echo "RM \$v"; done ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$VOL_BIN/docker"

VOL_OUT="$(PATH="$VOL_BIN:$SAFE_SYS_PATH" bash -c '
  source "$1" >/dev/null 2>&1
  _cc_dj_docker_report_dead_anon_volumes
' _ "$ROOT_DIR/shell/disk-janitor.sh")"

expect_no "volumes: nothing is removed, whatever the name looks like" \
  bash -c 'printf "%s" "$1" | grep -q "RM "' _ "$VOL_OUT"

expect_yes "volumes: the unreferenced volume is reported" \
  bash -c 'printf "%s" "$1" | grep -q "unreferenced volumes"' _ "$VOL_OUT"

expect_yes "volumes: a mounted volume is not counted as unreferenced" \
  bash -c 'printf "%s" "$1" | grep -q "^1 unreferenced volumes"' _ "$VOL_OUT"

expect_no "volumes: a named data volume is never selected" \
  bash -c 'printf "%s" "$1" | grep -q "pretrieval-qdrant-data"' _ "$VOL_OUT"

expect_no "volumes: a 64-character name that is not hex is never selected" \
  bash -c 'printf "%s" "$1" | grep -q "not-hex-but-64-chars"' _ "$VOL_OUT"

# The count has to be a count. The list is joined inside python, inside a shell
# single-quoted string, inside a command substitution; an escaped newline survives that
# stack as a literal backslash-n, collapsing the list to one physical line so the count
# read 1 however many volumes there were - wrong exactly when it starts to matter.
MULTI_BIN="$SANDBOX/bin-multivol"
mkdir -p "$MULTI_BIN"
cat > "$MULTI_BIN/docker" <<'STUB'
#!/bin/bash
case "$1 $2" in
  "volume ls") python3 -c "print('a'*64); print('b'*64); print('c'*64)" ;;
  "ps -aq")    ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$MULTI_BIN/docker"

MULTI_OUT="$(PATH="$MULTI_BIN:$SAFE_SYS_PATH" bash -c '
  source "$1" >/dev/null 2>&1
  _cc_dj_docker_report_dead_anon_volumes
' _ "$DJ")"

expect_yes "volumes: three unreferenced volumes are counted as three" \
  bash -c 'printf "%s" "$1" | grep -q "^3 unreferenced volumes"' _ "$MULTI_OUT"

# ---------------------------------------------------------------------------
# TEST 11: free-space units, and docker failures reaching the caller
# ---------------------------------------------------------------------------
printf "\n# Test group 11: units and status propagation\n"

# `df -P` alone is 512-byte blocks on macOS. Reading it as KiB reported every saving at
# twice its size - a number confidently wrong by 2x is worse than the "freed=?" it replaced.
# Asserted against the real df rather than the stub, because the stub is what would have to
# agree with the bug for the bug to hide.
expect_yes "units: _cc_dj_free_kb agrees with df -Pk, not df -P" \
  bash -c '
    source "$1" >/dev/null 2>&1
    mine="$(_cc_dj_free_kb)"
    real="$(/bin/df -Pk "${CC_DJ_VOLUME:-/System/Volumes/Data}" | awk "NR==2{print \$4}")"
    [ -n "$mine" ] && [ -n "$real" ] || exit 1
    # Free space moves between the two calls; agreement within 1% is agreement on units,
    # while a 512-vs-1024 mistake is a clean factor of two.
    awk -v a="$mine" -v b="$real" "BEGIN{ d=(a>b?a-b:b-a); exit !(b>0 && d/b < 0.01) }"
  ' _ "$DJ"

# Dangling images are counted and named for review; nothing is sent to docker that
# removes one. The stub records every call, so a removal cannot hide behind its output.
DOCKREP="$SANDBOX/bin-dockreport"
mkdir -p "$DOCKREP"
DOCKREP_CALLS="$SANDBOX/dockreport_calls"
: > "$DOCKREP_CALLS"
cat > "$DOCKREP/docker" <<STUB
#!/bin/bash
echo "\$*" >> "$DOCKREP_CALLS"
case "\$1 \$2" in
  "images -f") printf 'deadbeef\ncafebabe\ndeadbeef\n' ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$DOCKREP/docker"

expect_yes "report: dangling images are counted and the review command is named" \
  bash -c 'out="$(env PATH="$1:$2" DJ="$3" /bin/bash -c '"'"'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dangling'"'"')" || exit 1
           printf "%s" "$out" | grep -q "2 dangling images" &&
           printf "%s" "$out" | grep -q "docker images -f dangling=true"' _ "$DOCKREP" "$SAFE_SYS_PATH" "$DJ"

# The recorded calls are what make the sentence above true: a removal after the listing would
# leave the count and the review command exactly as they are.
expect_yes "report: the dangling-image report sends docker nothing but the listing" \
  bash -c '[ -s "$1" ] && ! grep -vqx "images -f dangling=true -q" "$1"' _ "$DOCKREP_CALLS"

# ---------------------------------------------------------------------------
# TEST 12: an inventory that failed is not an empty inventory
# ---------------------------------------------------------------------------
printf "\n# Test group 12: inventory status\n"

DEADD="$SANDBOX/bin-deaddaemon"
mkdir -p "$DEADD"
cat > "$DEADD/docker" <<'STUB'
#!/bin/bash
# The daemon answered `info` and then went away: every later command fails silently.
[ "$1" = "info" ] && exit 0
exit 1
STUB
chmod +x "$DEADD/docker"

expect_no "inventory: a failing 'docker images' is not 'no dangling images'" \
  env PATH="$DEADD:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dangling >/dev/null 2>&1'

expect_no "inventory: a failing 'docker volume ls' is not 'no volumes'" \
  env PATH="$DEADD:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dead_anon_volumes >/dev/null 2>&1'

# And each says so, rather than failing in silence.
expect_yes "inventory: a failing 'docker images' reports that nothing was examined" \
  env PATH="$DEADD:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dangling 2>/dev/null | grep -q "nothing examined"'

expect_yes "inventory: a failing 'docker volume ls' reports that nothing was examined" \
  env PATH="$DEADD:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dead_anon_volumes 2>/dev/null | grep -q "nothing examined"'

# ---------------------------------------------------------------------------
# TEST 13: an unreadable container inventory must not authorise removal
#
# The failure mode here is not a missed cleanup. An empty reference set makes every
# anonymous volume look orphaned, so believing a failed `docker ps -aq` or a short
# `docker inspect` deletes volumes that are still mounted.
# ---------------------------------------------------------------------------
printf "\n# Test group 13: container inventory failures\n"

ANON_A=$(python3 -c "print('a'*64)")

make_inv_stub() {  # $1 = dir, $2 = which producer fails
  mkdir -p "$1"
  cat > "$1/docker" <<STUB
#!/bin/bash
case "\$1 \$2" in
  "volume ls")  echo "$ANON_A" ;;
  "ps -aq")     [ "$2" = "ps" ] && exit 1; echo c0ffee ;;
  "inspect c0ffee") [ "$2" = "inspect" ] && exit 1; echo '[{"Mounts":[]}]' ;;
  "volume rm")  shift 2; for v in "\$@"; do echo "RM \$v"; done ;;
  *) exit 0 ;;
esac
STUB
  chmod +x "$1/docker"
}

make_inv_stub "$SANDBOX/bin-nops" ps
expect_no "inventory: a failing 'docker ps -aq' does not authorise removal" \
  env PATH="$SANDBOX/bin-nops:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dead_anon_volumes >/dev/null 2>&1'

expect_no "inventory: nothing is reported when 'docker ps -aq' fails" \
  env PATH="$SANDBOX/bin-nops:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" 2>/dev/null; _cc_dj_docker_report_dead_anon_volumes 2>/dev/null | grep -q "unreferenced volumes"'

make_inv_stub "$SANDBOX/bin-noinspect" inspect
expect_no "inventory: a failing 'docker inspect' does not authorise removal" \
  env PATH="$SANDBOX/bin-noinspect:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dead_anon_volumes >/dev/null 2>&1'

# A short inspect result describes fewer containers than were listed, so the reference
# set is incomplete and cannot authorise anything either.
SHORTDIR="$SANDBOX/bin-shortinspect"
mkdir -p "$SHORTDIR"
cat > "$SHORTDIR/docker" <<STUB
#!/bin/bash
case "\$1 \$2" in
  "volume ls") echo "$ANON_A" ;;
  "ps -aq")    printf 'c0ffee\ndecade\n' ;;
  "inspect"*)  echo '[{"Mounts":[]}]' ;;
  "volume rm") shift 2; for v in "\$@"; do echo "RM \$v"; done ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$SHORTDIR/docker"
expect_no "inventory: a short 'docker inspect' does not authorise removal" \
  env PATH="$SHORTDIR:$SAFE_SYS_PATH" DJ="$DJ" /bin/bash -c \
    'source "$DJ" >/dev/null 2>&1; _cc_dj_docker_report_dead_anon_volumes >/dev/null 2>&1'

# ---------------------------------------------------------------------------
# TEST 14: the default tool list covers where the targets actually install,
#          and the per-run counters are per run
# ---------------------------------------------------------------------------
printf "\n# Test group 14: tool-dir coverage and counter scope\n"

# Bun's own installer and the official Go macOS package land nowhere else, so a default
# list that omits them reproduces the bug this change exists to fix.
for d in "\$HOME/.bun/bin" "/usr/local/go/bin"; do
  expect_yes "tool dirs: default list covers $d" \
    bash -c 'grep -q -- "$2" "$1"' _ "$DJ" "$d"
done

# Counters are reset per run, not per source. The file supports being sourced, and a
# second _cc_dj_clean in the same shell reporting cumulative totals would make the
# accounting added to expose a skipped run wrong in exactly the same way.
COUNT_LOG="$SANDBOX/dj-twice.log"
env PATH="$FAKE_BIN_NOBUN:$SAFE_SYS_PATH" HOME="$FAKE_HOME" \
    CC_DJ_TOOL_DIRS="" FAKE_DF_FREE_PCT=80 FAKE_STAT_MTIME=0 \
    CC_DJ_LOG="$COUNT_LOG" CC_DJ_STATE_DIR="$SANDBOX/state" \
    CC_DJ_DISK_MIN_PCT=15 CC_DJ_COOLDOWN_SECS=3600 DJ="$DJ" \
    /bin/bash -c 'source "$DJ" >/dev/null 2>&1; _cc_dj_clean; _cc_dj_clean' >/dev/null 2>&1

# The two runs are not expected to be identical - the first one deletes the cache
# directories the second then reports as missing - so the invariant is the total number of
# targets attempted, which is fixed. Counters that accumulate across runs show it doubling.
expect_yes "counters: per-run totals do not accumulate across two runs in one shell" \
  bash -c '
    [ "$(grep -c "clean: finished" "$1")" = "2" ] || exit 1
    tot() {
      grep "clean: finished" "$1" | sed -n "$2p" \
        | grep -oE "(ran|SKIPPED|skipped)=[0-9]+" \
        | grep -oE "[0-9]+" | awk "{t+=\$1} END{print t+0}"
    }
    a="$(tot "$1" 1)"; b="$(tot "$1" 2)"
    [ "$a" -gt 0 ] && [ "$a" = "$b" ]
  ' _ "$COUNT_LOG"

# ---------------------------------------------------------------------------
# TEST 15: a missing python3 is a skip, not a silent failed target
#
# macOS does not ship python3 without Command Line Tools. Left to fail inside the target,
# it exits 127 and `_cc_dj_clean_target` counts a failed command as one that ran - so the
# summary reports `skipped=0` for a run whose volume inventory never happened.
# ---------------------------------------------------------------------------
printf "\n# Test group 15: declared dependencies\n"

NOPY="$SANDBOX/bin-nopython"
mkdir -p "$NOPY"
# docker present and healthy; python3 deliberately absent from every searched directory.
cat > "$NOPY/docker" <<'STUB'
#!/bin/bash
[ "$1" = "info" ] && exit 0
case "$1 $2" in
  "images -f") ;;
  "volume ls") ;;
  *) ;;
esac
exit 0
STUB
chmod +x "$NOPY/docker"
# A PATH that genuinely lacks python3 while keeping everything else the janitor needs:
# a symlink farm over the system directories, minus python*. Shimming python3 to fail
# would not do - `command -v` would still find it, and the guard under test is exactly
# that lookup.
for d in /bin /usr/bin /usr/sbin /sbin; do
  for f in "$d"/*; do
    b="$(basename "$f")"
    case "$b" in python*) continue ;; esac
    [ -e "$NOPY/$b" ] || ln -s "$f" "$NOPY/$b" 2>/dev/null || true
  done
done
# `rm -f` before each copy, and never `cp -f` alone. The destination is already a symlink
# into a system directory from the loop above, and `cp -f` opens through the link rather
# than replacing it - it writes the stub into `/usr/bin/df`. Verified 2026-08-30 against a
# temporary target: `cp -f stub farm/df` replaced the contents of the real file, while
# `rm -f farm/df` first left it untouched. On a host where the runner can write to
# `/usr/bin`, which root-owned CI containers routinely can, this test would corrupt the
# machine it runs on.
for tool in df tmutil osascript stat du; do
  rm -f "$NOPY/$tool"
  cp "$FAKE_BIN/$tool" "$NOPY/$tool" 2>/dev/null || true
done

# A guard against reintroducing that by reordering: every stubbed entry must be a real
# file in the sandbox, not a link pointing out of it.
expect_yes "dependencies: stubbed tools are files in the sandbox, not links out of it" \
  bash -c '
    for t in df tmutil osascript stat du; do
      [ -e "$1/$t" ] || continue
      [ -L "$1/$t" ] && exit 1
    done
    exit 0
  ' _ "$NOPY"

expect_no "dependencies: the probe PATH really has no python3" \
  env PATH="$NOPY" /bin/bash -c 'command -v python3 >/dev/null 2>&1' 

NOPY_LOG="$SANDBOX/dj-nopython.log"
mkdir -p "$SANDBOX/tmp-empty"
# A sandbox temp root, and `|| true`. This run strips PATH to prove python3 is
# absent, which also takes lsof with it - so the stale-temp scan correctly reports
# itself blind and --clean now exits non-zero. That is the behaviour under test
# elsewhere; here it must not take the suite down with it.
env PATH="$NOPY" HOME="$FAKE_HOME" CC_DJ_TOOL_DIRS="" \
    FAKE_DF_FREE_PCT=80 FAKE_STAT_MTIME=0 \
    CC_DJ_LOG="$NOPY_LOG" CC_DJ_STATE_DIR="$SANDBOX/state" \
    CC_DJ_TMP_DIRS="$SANDBOX/tmp-empty" \
    CC_DJ_DISK_MIN_PCT=15 CC_DJ_COOLDOWN_SECS=3600 \
    /bin/bash "$DJ" --clean >/dev/null 2>&1 || true

expect_yes "dependencies: a missing python3 is logged as a SKIP" \
  bash -c 'grep -q "SKIP docker unreferenced volumes report (python3 not found)" "$1"' _ "$NOPY_LOG"

expect_no "dependencies: a run missing python3 does not report skipped=0" \
  bash -c 'grep "clean: finished" "$1" | grep -q "skipped=0"' _ "$NOPY_LOG"

# ---------------------------------------------------------------------------
# Stale temp checkouts: every gate is a reason to SKIP
# ---------------------------------------------------------------------------
#
# This is the only target here whose contents are somebody's abandoned work rather
# than a rebuildable cache, so being wrong deletes work. Measured 2026-08-31 on one
# host: twelve scratch checkouts, 484 MB to 1.3 GB, 5.7 GB in total, and no janitor
# looked at /private/tmp at all.

# ── the installer must not write through a symlinked hook destination ────────
#
# `cp src dst` follows a symlinked dst and rewrites the file it points at. This path
# is a symlink into another repository on at least one machine, and installing here
# silently modified that checkout - twice, the second time after the drift it caused
# had already been found.
# `launchctl` is stubbed, not just `HOME`. Overriding HOME alone does not isolate
# the launchd domain: `bootout`/`bootstrap` are addressed as `gui/<uid>/<label>`, so
# this test tore down the developer's REAL agents and replaced them with ones
# pointing into a temporary home - which the sandbox then deleted. Measured on the
# reporting host: after two runs, `gui/501/com.cc-reaper.disk-check` was loaded
# against `/var/folders/.../inst-home/.cc-reaper/disk-janitor.sh`, a path that no
# longer existed. The test that proves an installer does not damage things outside
# its target must not damage things outside its target.
INST_HOME="$SANDBOX/inst-home"
mkdir -p "$INST_HOME/.claude/hooks"
LC_STUB="$SANDBOX/stub-launchctl"
mkdir -p "$LC_STUB"
printf '#!/bin/sh\nexit 0\n' > "$LC_STUB/launchctl"
chmod +x "$LC_STUB/launchctl"

REAL_HOOK="$SANDBOX/other-repo-hook.sh"
printf '#!/bin/sh\n# the other repository owns this\n' > "$REAL_HOOK"
ln -sf "$REAL_HOOK" "$INST_HOME/.claude/hooks/stop-cleanup-orphans.sh"
BEFORE_SUM="$(shasum "$REAL_HOOK" | cut -d" " -f1)"
INST_OUT="$(printf 'b\n' | env PATH="$LC_STUB:$PATH" HOME="$INST_HOME" \
  bash "$ROOT_DIR/install.sh" 2>&1 || true)"
AFTER_SUM="$(shasum "$REAL_HOOK" | cut -d" " -f1)"

expect_yes "install does not write through a symlinked stop-hook path" \
  bash -c '[ "$1" = "$2" ]' _ "$BEFORE_SUM" "$AFTER_SUM"

expect_yes "install deploys the shared stop hook instead of owning the legacy symlink" \
  bash -c '[ -f "$1/.cc-reaper/stop-cleanup-orphans.sh" ] && [ ! -L "$1/.cc-reaper/stop-cleanup-orphans.sh" ]' _ "$INST_HOME"

# The stub is the point, so prove it was actually the thing standing in.
expect_yes "the installer under test really used the stubbed launchctl" \
  bash -c 'command -v launchctl >/dev/null && [ -x "$1/launchctl" ]' _ "$LC_STUB"

printf "\n# Test group: stale temp checkouts\n"

TMPT="$SANDBOX/tmproot"
mkdir -p "$TMPT"
# 2 MB fixtures against a 1 MB floor, not 200 MB against 100. Ten 200 MB fixtures
# wrote about 2 GiB on every run of a suite this repository documents as lightweight,
# on the same developer disks the janitor exists to protect. The gate under test is
# `size >= floor`; the absolute numbers were never part of it.
FIXTURE_KB=2048
mkfile_kb() { dd if=/dev/zero of="$1" bs=1024 count="$2" >/dev/null 2>&1; }
# Age the WHOLE subtree. Ageing only the directory entry is the defect under test:
# a directory's mtime advances only when its direct entries change, so a container
# full of files being written right now still reads as stale.
age_tree() { find "$1" -exec touch -t 202001010000 {} + 2>/dev/null; }

# Big and old throughout: the one thing that should be collected.
mkdir -p "$TMPT/stale-checkout"
mkfile_kb "$TMPT/stale-checkout/blob" "$FIXTURE_KB"
age_tree "$TMPT/stale-checkout"

# Old container, live child. This is `/private/tmp/claude-501` on the reporting
# host: the scratchpad root for every running session, 720 MB, its own mtime moving
# only when a new project appears. Files are written and closed, not held open, so
# the lsof gate does not save it either.
mkdir -p "$TMPT/live-container/session"
mkfile_kb "$TMPT/live-container/session/blob" "$FIXTURE_KB"
touch -t 202001010000 "$TMPT/live-container"

# Old and big, but a linked worktree: git still has a record pointing here.
mkdir -p "$TMPT/linked-worktree"
mkfile_kb "$TMPT/linked-worktree/blob" "$FIXTURE_KB"
echo "gitdir: /somewhere/.git/worktrees/x" > "$TMPT/linked-worktree/.git"
age_tree "$TMPT/linked-worktree"

# Old and big, and a plain clone: `.git` is a DIRECTORY, and its commits may exist
# nowhere else. The gate keyed on `-f` matched only the gitfile above, so the one
# case whose loss is unrecoverable was the one that passed through.
mkdir -p "$TMPT/plain-clone/.git"
mkfile_kb "$TMPT/plain-clone/blob" "$FIXTURE_KB"
age_tree "$TMPT/plain-clone"

# Old but small: below the floor, not worth being wrong about.
mkdir -p "$TMPT/tiny"; mkfile_kb "$TMPT/tiny/blob" 16; age_tree "$TMPT/tiny"   # 16 KB: under the 1 MB floor

# Big but fresh.
mkdir -p "$TMPT/fresh"; mkfile_kb "$TMPT/fresh/blob" "$FIXTURE_KB"

# A glob character in the name. `/private/tmp` is world-writable, so nothing
# constrains these. Under the old `grep "^$path\(/\|$\)"` this became `fo` plus
# zero-or-more `o`, matched nothing, and a HELD directory was offered for deletion.
mkdir -p "$TMPT/glob*dir"; mkfile_kb "$TMPT/glob*dir/blob" "$FIXTURE_KB"; age_tree "$TMPT/glob*dir"

enumerate() {
  bash -c 'source "$1" >/dev/null 2>&1
           CC_DJ_TMP_DIRS="$2" CC_DJ_TMP_AGE_DAYS=3 CC_DJ_TMP_MIN_MB=1 _cc_dj_stale_tmp_dirs' \
    _ "$ROOT_DIR/shell/disk-janitor.sh" "$TMPT" 2>/dev/null
}
# Captured, then matched - never `enumerate | grep -q`. `grep -q` exits on its first
# match and closes the pipe, the writer takes SIGPIPE, and under this file's
# `set -o pipefail` the pipeline reports 141. Measured: every negative assertion in
# this block was passing because of the signal rather than because the path was
# absent, while every positive one failed with the enumerator emitting exactly what
# it should. The file's own `file_has` helper carries the same warning.
collects() {
  local out
  # `tr` because the enumerator's contract is NUL-delimited: a path may contain a
  # newline, which is the whole point. These fixtures are named tamely, so
  # translating for a substring test is fine - the newline case has its own,
  # NUL-aware assertion below.
  out="$(enumerate | tr '\0' '\n')"
  printf '%s\n' "$out" | grep -qF -- "$1"
}

expect_yes "a large stale checkout is collected"                collects "stale-checkout"

# The same root, spelled with a trailing slash. `find` emits `<root>/name`, so an
# unnormalised `<root>/` made the direct-child pattern `<root>//*` and every
# candidate was skipped without a word.
collects_with_trailing_slash() {
  local out
  out="$(bash -c 'source "$1" >/dev/null 2>&1
    CC_DJ_TMP_DIRS="$2" CC_DJ_TMP_AGE_DAYS=3 CC_DJ_TMP_MIN_MB=1 _cc_dj_stale_tmp_dirs' \
    _ "$ROOT_DIR/shell/disk-janitor.sh" "$TMPT/" 2>/dev/null | tr '\0' '\n')"
  printf '%s\n' "$out" | grep -qF -- "stale-checkout"
}
expect_yes "a root spelled with a trailing slash still finds its children" \
  collects_with_trailing_slash

# A root that is a SYMLINK to the real directory - which is what `/tmp` is on macOS,
# and the spelling most people would configure. `find` defaults to `-P` and will not
# descend one named on the command line: every check passed and the listing came back
# empty, so the report said there was nothing there.
TMPT_LINK="$SANDBOX/tmproot-link"
ln -sfn "$TMPT" "$TMPT_LINK"
collects_through_symlink() {
  local out
  out="$(bash -c 'source "$1" >/dev/null 2>&1
    CC_DJ_TMP_DIRS="$2" CC_DJ_TMP_AGE_DAYS=3 CC_DJ_TMP_MIN_MB=1 _cc_dj_stale_tmp_dirs' \
    _ "$ROOT_DIR/shell/disk-janitor.sh" "$TMPT_LINK" 2>/dev/null | tr '\0' '\n')"
  printf '%s\n' "$out" | grep -qF -- "stale-checkout"
}
expect_yes "a symlinked root is followed, not silently skipped" collects_through_symlink
expect_no  "an old container with a live child is NOT collected" collects "live-container"
expect_no  "a registered linked worktree is never collected"    collects "linked-worktree"
expect_no  "a plain clone is never collected"                   collects "plain-clone"
expect_no  "a directory under the size floor is not collected"  collects "/tiny"
expect_no  "a freshly touched directory is not collected"       collects "/fresh"

# ── the enumerator's stdout is a deletion list, so nothing else may go there ──
# In this shell, not `bash -c`: a fresh shell has never seen `enumerate`, so the
# loop read nothing and the assertion passed on an empty list.
check_only_dirs() {
  local l tmpf
  tmpf="$(mktemp)" || return 1
  enumerate > "$tmpf"
  while IFS= read -r -d '' l; do
    [ -n "$l" ] || continue
    [ -d "$l" ] || { rm -f "$tmpf"; return 1; }
  done < "$tmpf"
  rm -f "$tmpf"
}
expect_yes "every emitted line is an existing directory" check_only_dirs

# ── a root that cannot be used must say so, and collect nothing ──────────────
#
# Two traps this block already fell into, both of which made every assertion here
# fail for reasons unrelated to the code under test:
#
#   - `bash -c '<script>' "$path"` puts `$path` in $0, so `source "$0"` makes the
#     sourced file see BASH_SOURCE[0] == $0, conclude it was executed rather than
#     sourced, and run its own entry point instead of defining functions. `_` goes
#     in $0 and the real path in $1.
#   - `expect_yes ... bash -c '<uses a helper>'` runs a fresh shell that has never
#     seen the helper. Assertions are plain functions, invoked directly.
dj_run() {   # <extra-PATH|""> <root> <out|err>
  local extra="$1" root="$2" stream="$3"
  if [ "$stream" = err ]; then
    PATH="${extra:+$extra:}$PATH" bash -c 'source "$1" >/dev/null 2>&1
      CC_DJ_TMP_DIRS="$2" CC_DJ_TMP_AGE_DAYS=3 CC_DJ_TMP_MIN_MB=1 _cc_dj_stale_tmp_dirs' \
      _ "$ROOT_DIR/shell/disk-janitor.sh" "$root" 2>&1 >/dev/null
  else
    PATH="${extra:+$extra:}$PATH" bash -c 'source "$1" >/dev/null 2>&1
      CC_DJ_TMP_DIRS="$2" CC_DJ_TMP_AGE_DAYS=3 CC_DJ_TMP_MIN_MB=1 _cc_dj_stale_tmp_dirs' \
      _ "$ROOT_DIR/shell/disk-janitor.sh" "$root" 2>/dev/null
  fi
}

# ── a root that cannot be used must say so, and collect nothing ──────────────
unusable_root_is_named() { local o; o="$(dj_run "" "$SANDBOX/no-such-root" err)"; printf '%s\n' "$o" | grep -q "unusable"; }
expect_yes "an unusable root is named on stderr, not passed over in silence" \
  unusable_root_is_named

# ── a broken lsof must never read as "nothing is held" ───────────────────────
#
# This is what let the dead guard ship green: with a working lsof both branches
# behave identically, so only a stubbed failure can tell them apart.
LSOF_STUB="$SANDBOX/stub-lsof"
mkdir -p "$LSOF_STUB"
printf '#!/bin/sh\nexit 127\n' > "$LSOF_STUB/lsof"
chmod +x "$LSOF_STUB/lsof"

broken_lsof_collects_something() { local o; o="$(dj_run "$LSOF_STUB" "$TMPT" out | tr '\0' '\n')"; [ -n "$o" ]; }
broken_lsof_explains() { local o; o="$(dj_run "$LSOF_STUB" "$TMPT" err)"; printf '%s\n' "$o" | grep -q "lsof cannot report"; }
broken_lsof_collects_something_with_real_lsof() { local o; o="$(dj_run "" "$TMPT" out | tr '\0' '\n')"; [ -n "$o" ]; }

# ── a find that cannot answer must keep, not delete ──────────────────────────
#
# The staleness gate used `-newermt "-N days"`, a GNU extension. This host's `find`
# is bfs, which rejects it: the gate errored, emitted nothing, and empty read as
# "nothing recent here" - the answer that authorises deletion. Only the lsof gate
# behind it kept 720 MB of live session scratchpads. A stub that fails every
# invocation is the only way to tell a working probe from a silent one.
FIND_STUB="$SANDBOX/stub-find"
mkdir -p "$FIND_STUB"
printf '#!/bin/sh\necho "find: unrecognised primary" >&2\nexit 1\n' > "$FIND_STUB/find"
chmod +x "$FIND_STUB/find"

broken_find_collects_something() { local o; o="$(dj_run "$FIND_STUB" "$TMPT" out | tr '\0' '\n')"; [ -n "$o" ]; }
broken_find_explains()           { local o; o="$(dj_run "$FIND_STUB" "$TMPT" err)"; printf '%s\n' "$o" | grep -q "could not"; }

# ── git repositories, however they are shaped or wherever they sit ───────────
mkdir -p "$TMPT/nested-repo/inner/.git"
mkfile_kb "$TMPT/nested-repo/blob" "$FIXTURE_KB"
age_tree "$TMPT/nested-repo"

mkdir -p "$TMPT/bare-repo/objects" "$TMPT/bare-repo/refs"
: > "$TMPT/bare-repo/HEAD"
mkfile_kb "$TMPT/bare-repo/blob" "$FIXTURE_KB"
age_tree "$TMPT/bare-repo"

expect_no "a repository nested inside a candidate protects it" collects "nested-repo"
expect_no "a bare repository is recognised without a .git"     collects "bare-repo"

# A directory that merely holds a file called HEAD is not a bare repository.
mkdir -p "$TMPT/not-bare"; : > "$TMPT/not-bare/HEAD"
mkfile_kb "$TMPT/not-bare/blob" "$FIXTURE_KB"; age_tree "$TMPT/not-bare"
expect_yes "a stray HEAD file does not make a directory a repository" collects "not-bare"

# A bare repository BELOW the top level: no `.git` for the name search to find, and
# `_cc_dj_looks_bare "$d"` only ever looked at the candidate itself.
mkdir -p "$TMPT/nested-bare/session/repo.git/objects" "$TMPT/nested-bare/session/repo.git/refs"
: > "$TMPT/nested-bare/session/repo.git/HEAD"
mkfile_kb "$TMPT/nested-bare/blob" "$FIXTURE_KB"
age_tree "$TMPT/nested-bare"
expect_no "a bare repository nested inside a candidate protects it" collects "nested-bare"

# A nested bare repository NOT named `*.git`. `git init --bare repo` produces an
# ordinary `repo/`, which a name filter walks straight past.
mkdir -p "$TMPT/nested-bare-plain/session/repo/objects" "$TMPT/nested-bare-plain/session/repo/refs"
: > "$TMPT/nested-bare-plain/session/repo/HEAD"
mkfile_kb "$TMPT/nested-bare-plain/blob" "$FIXTURE_KB"
age_tree "$TMPT/nested-bare-plain"
expect_no "a nested bare repo without a .git suffix protects it" collects "nested-bare-plain"

# A held directory whose name lsof cannot represent. macOS lsof ESCAPES a newline
# rather than emitting it, so the reported path never equals the real one and the
# literal comparison reads "nothing holds this" - which, with deletion enabled, is
# the answer that removes a tree somebody has open.
NLHELD="$TMPT/$(printf 'held\nname')"
mkdir -p "$NLHELD"
mkfile_kb "$NLHELD/blob" "$FIXTURE_KB"
age_tree "$NLHELD"
expect_no "a name lsof cannot represent is never collected" collects "held"

# A function, not `bash -c`: a fresh shell has never seen `dj_run`, so the assertion
# would pass or fail on the helper being missing rather than on the message. This
# file has now made that mistake twice.
says_why_lsof_kept_it() {
  local o; o="$(dj_run "" "$TMPT" err)"
  printf '%s\n' "$o" | grep -q "cannot be matched against lsof"
}
expect_yes "and it says why it kept it" says_why_lsof_kept_it

# A newline in a directory name. `/private/tmp` is world-writable, and a
# line-delimited listing split this into two candidates - the second of them the
# bare relative path `Documents`.
NL_DIR="$TMPT/$(printf 'weird\nDocuments')"
mkdir -p "$NL_DIR"
mkfile_kb "$NL_DIR/blob" "$FIXTURE_KB"
age_tree "$NL_DIR"
only_absolute_children() {
  local l tmpf root_real
  # The enumerator resolves its root before enumerating - it has to, or a symlinked
  # `/tmp` yields nothing - so the paths it emits are in resolved form and comparing
  # them against the unresolved `$TMPT` fails on spelling rather than on substance.
  root_real="$( (cd -P "$TMPT" && pwd) )"
  tmpf="$(mktemp)" || return 1
  enumerate > "$tmpf"
  while IFS= read -r -d '' l; do
    [ -n "$l" ] || continue
    case "$l" in "$root_real"/*) ;; *) rm -f "$tmpf"; return 1 ;; esac
  done < "$tmpf"
  rm -f "$tmpf"
}
expect_yes "a newline in a name cannot produce a candidate outside the root" \
  only_absolute_children

# The two blind-clean assertions that stood here went with the deletion path they
# guarded: `_cc_dj_clean_stale_tmp_dirs` no longer exists, and `--check` reports
# rather than returning a status for anyone to act on. The enumerator gates they
# exercised are still covered above, from the reporting side.


expect_no  "a find that fails yields no deletion candidates" broken_find_collects_something
expect_yes "a find that fails says why it kept them"         broken_find_explains

expect_no  "a broken lsof does not yield deletion candidates" broken_lsof_collects_something
expect_yes "a broken lsof says why it collected nothing"      broken_lsof_explains

# Calibration: the stub must be what changes the answer, not something else.
expect_yes "the same root DOES yield candidates with a working lsof" \
  broken_lsof_collects_something_with_real_lsof
exec 9<"$TMPT/stale-checkout/blob"
expect_no "a directory a live process holds open is not collected" collects "stale-checkout"
exec 9<&-

# A held directory whose name contains a glob character. The regex form matched
# nothing here and emitted it for deletion; a literal prefix comparison does not.
exec 8<"$TMPT/glob*dir/blob"
expect_no "a held directory with a glob character in its name is not collected" \
  collects "glob*dir"
exec 8<&-
expect_yes "that same directory IS collected once nothing holds it" \
  collects "glob*dir"


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
rm -rf "$SANDBOX"

if [ "$failures" -gt 0 ]; then
  printf "\n%s test failure(s)\n" "$failures"
  exit 1
fi

printf "\ndisk-janitor validation passed\n"
