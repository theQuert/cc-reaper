#!/usr/bin/env bash
# worktree-janitor (stima-api#7904):
#   A  a `--session` sweep probes the repository lock before any scan. With a live holder it logs
#      the defer line and ends at once, having run no process, transcript or session scan; with the
#      lock free it scans as before.
#   B  a Claude session record that cannot be parsed is read once more after a second, at most five
#      times per sweep; one that stays broken is still an unknown record.
#   C  the host lock yields one way (stima-api#13464): a --repo run started while a run over every
#      repository is live ends at once, status 0, with one line naming that run's pid and seconds,
#      and touches no tree; a run over every repository started beside a --repo run runs; --repo runs
#      of other scopes both run, of one scope the second yields; a dead holder stops neither kind.
# Real git repositories; lsof and jq are counting stubs. TAP-style; set WJ_SCRIPT to test another
# copy of the janitor.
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
pids=""
cleanup() {
  local p
  for p in $pids; do kill "$p" 2>/dev/null; done
  rm -rf "${T:?}"
}
trap cleanup EXIT
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
G() { git -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

ORIGIN="$T/origin.git"; PRIMARY="$T/primary"
G init -q --bare "$ORIGIN" -b main
G clone -q "$ORIGIN" "$PRIMARY" 2>/dev/null
echo init > "$PRIMARY/README.md"
G -C "$PRIMARY" add README.md
G -C "$PRIMARY" commit -qm init
G -C "$PRIMARY" push -q origin main
G -C "$PRIMARY" worktree add -q -b A "$T/wt-A" main

STUBS="$T/stubs"; mkdir -p "$STUBS"
LSOF_CALLS="$T/lsof-calls"; JQ_CALLS="$T/jq-calls"
export LSOF_CALLS JQ_CALLS
: > "$LSOF_CALLS"; : > "$JQ_CALLS"
cat > "$STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
echo x >> "$LSOF_CALLS"
case " $* " in
  *" -p "*" -d cwd "*)
    pid=""; prev=""; for a in "$@"; do [ "$prev" = -p ] && pid="$a"; prev="$a"; done
    [ -z "${PID_CWD:-}" ] || printf 'p%s\nn%s\n' "$pid" "$PID_CWD" ;;
  *" -d cwd "*) [ -z "${HOLDERS_OK:-}" ] || printf 'p1\nn/\n' ;;
  *) printf 'p1\nn/dev/null\n' ;;
esac
STUB
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
REAL_JQ="$(command -v jq)"; export REAL_JQ
# jq fails (a record being rewritten) for the first BREAK_FIRST reads of BREAK_FILES, one per
# line, every read when BREAK_FIRST is `all`; each read of a record is counted.
cat > "$STUBS/jq" <<'STUB'
#!/usr/bin/env bash
last=""; for a in "$@"; do last="$a"; done
if [ -n "${BREAK_FILES:-}" ] && printf '%s\n' "$BREAK_FILES" | grep -qxF "$last"; then
  echo x >> "$JQ_CALLS"
  n="$(grep -c . "$JQ_CALLS")"
  if [ "${BREAK_FIRST:-all}" = all ] || [ "$(grep -c "" "$last.reads" 2>/dev/null || echo 0)" -lt "$BREAK_FIRST" ]; then
    echo x >> "$last.reads"
    echo "jq: parse error: Unfinished string" >&2
    exit 5
  fi
fi
exec "$REAL_JQ" "$@"
STUB
# Counts every `sleep 1` (a settle wait) and runs it for real unless SLEEP_FAST=1.
cat > "$STUBS/sleep" <<'STUB'
#!/usr/bin/env bash
[ "$*" = 1 ] && echo x >> "$SLEEP_CALLS"
[ "${SLEEP_FAST:-}" = 1 ] || exec /bin/sleep "$@"
STUB
SLEEP_CALLS="$T/sleep-calls"; export SLEEP_CALLS; : > "$SLEEP_CALLS"
chmod +x "$STUBS"/*

SESSIONS="$T/claude-sessions"; PROJECTS="$T/claude-projects"; mkdir -p "$SESSIONS" "$PROJECTS"
export CC_WJ_CONFIG="$T/no-config" CC_WJ_ROOT="$T" CC_WJ_LOG="$T/wj.log" CC_WJ_STATE_DIR="$T/state"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_CLAUDE_SESSIONS="$SESSIONS" CC_WJ_CLAUDE_PROJECTS="$PROJECTS"
export CC_WJ_CODEX_LOCKS="$T/no-codex-locks" CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite"
export CC_WJ_ARCHIVE_DIR="$T/no-archive" CC_WJ_LAUNCHAGENTS_DIRS="$T/no-launchagents" CC_WJ_SPOTCHECK_LOG="$T/spot.log"

# ─── A: the repository lock is probed before any scan ─────────────────────────

LOCK="$PRIMARY/.git/cc-reaper-worktree-janitor.lock"
# A forked background job shows its parent's command line until it has exec'd: the lock records
# what the holder runs, so wait for `sleep` to be what ps says.
exec_settled() { local i=0; while [ "$i" -lt 200 ] && ! ps -o command= -p "$1" 2>/dev/null | grep -q '^sleep 600'; do i=$((i + 1)); sleep 0.05; done; }
sleep 600 </dev/null >/dev/null 2>&1 &
holder=$!; pids="$pids $holder"
exec_settled "$holder"
mkdir "$LOCK"
echo "$holder" > "$LOCK/pid"
ps -o command= -p "$holder" > "$LOCK/cmd"

session_sweep() { # <output file>
  PATH="$STUBS:$PATH" CC_WJ_DETACHED=1 CC_WJ_SESSION_DIR="$PRIMARY" CC_WJ_SESSION_APPLY=1 CC_WJ_HARNESS=claude \
    bash "$WJ" --session > "$1" 2>&1 </dev/null
}

: > "$LSOF_CALLS"
session_sweep "$T/held.txt" >/dev/null
check "A held: the defer line names the holder and the repository lock" \
  grep -qF "worktree-janitor: another worktree-janitor sweep (pid $holder) holds $LOCK; deferred to it and removed nothing in this repository" "$T/held.txt"
check "A held: the session sweep still ends with status=0" grep -q 'session sweep ended .* status=0$' "$T/held.txt"
check "A held: no process scan ran" test ! -s "$LSOF_CALLS"
refute "A held: no disk-pressure or scan output, nothing was examined" grep -q 'WORKTREE\|Summary:' "$T/held.txt"
check "A held: the holder's lock is untouched" test "$(cat "$LOCK/pid")" = "$holder"

# A holder that is not alive is no holder: the sweep scans and takes the lock itself.
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
: > "$LSOF_CALLS"
session_sweep "$T/dead.txt" >/dev/null
refute "A dead holder: no defer line" grep -qF 'deferred to it' "$T/dead.txt"
check "A dead holder: the process scan ran" test -s "$LSOF_CALLS"
check "A dead holder: the lock is released afterwards" test ! -e "$LOCK"

: > "$LSOF_CALLS"
session_sweep "$T/free.txt" >/dev/null
refute "A free: no defer line" grep -qF 'deferred to it' "$T/free.txt"
check "A free: the process scan ran, as before" test -s "$LSOF_CALLS"

# The lock itself is unchanged: a live holder is deferred to, one past 60 minutes is taken over, and
# the read-only probe says which, without touching the lock.
sleep 600 </dev/null >/dev/null 2>&1 &
holder2=$!; pids="$pids $holder2"
exec_settled "$holder2"
L2="$T/probe.lock"; mkdir "$L2"
echo "$holder2" > "$L2/pid"; ps -o command= -p "$holder2" > "$L2/cmd"
lockfn() { PATH="$STUBS:$PATH" bash -c 'source "$1" >/dev/null 2>&1; shift; "$@"; echo "rc=$?"' _ "$WJ" "$@"; }
check "lock: a fresh live holder is deferred to (status 2)" test "$(lockfn _cc_wj_lock "$L2" | tail -n 1)" = rc=2
check "lock: the probe reports it held (status 0)" test "$(lockfn _cc_wj_lock_live "$L2")" = rc=0
touch -t "$(date -v-2H '+%Y%m%d%H%M.%S' 2>/dev/null || date -d '2 hours ago' '+%Y%m%d%H%M.%S')" "$L2"
check "lock: the probe reports a holder past 60 minutes (status 2)" test "$(lockfn _cc_wj_lock_live "$L2")" = rc=2
out="$(lockfn _cc_wj_lock "$L2")"
check "lock: a live holder past 60 minutes is taken over, as before" \
  test "$(printf '%s\n' "$out" | grep -c "has held $L2 for over 60 minutes; taking it over")" -eq 1
check "lock: and the lock is then this run's" test "$(cat "$L2/pid")" != "$holder2"
rm -f "$L2/pid" "$L2/cmd"; rmdir "$L2"
check "lock: a free lock is not held (status 1)" test "$(lockfn _cc_wj_lock_live "$L2")" = rc=1
# A sweep between its mkdir and its writes: a fresh directory with no pid or cmd is a holder.
mkdir "$L2"
check "lock: a fresh empty lock directory (mkdir before the writes) is held (status 0)" test "$(lockfn _cc_wj_lock_live "$L2")" = rc=0
check "lock: and a sweep defers to it (status 2)" test "$(lockfn _cc_wj_lock "$L2" | tail -n 1)" = rc=2
rmdir "$L2"

# A lock path that is not a directory is a wedge, never a holder (stima-api#7895): a 0-byte file left
# there by a heartbeat `touch` made every later sweep skip the repository with status=1.
: > "$LOCK"
: > "$LSOF_CALLS"
session_sweep "$T/file.txt" >/dev/null
check "file lock: the line names it and says it was removed" \
  grep -qF "worktree-janitor: the sweep lock $LOCK was a file, not a lock directory; removed it and took the lock" "$T/file.txt"
check "file lock: the repository was examined" test -s "$LSOF_CALLS"
refute "file lock: no could-not-be-taken line" grep -qF 'could not be taken' "$T/file.txt"
check "file lock: the session sweep ends with status=0" grep -q 'session sweep ended .* status=0$' "$T/file.txt"
check "file lock: it is gone or a directory afterwards" bash -c '[ ! -e "$1" ] || [ -d "$1" ]' _ "$LOCK"
rm -f "${LOCK:?}"
ln -s "$T/nowhere" "$LOCK"
: > "$LSOF_CALLS"
session_sweep "$T/link.txt" >/dev/null
check "dangling link lock: the line names it and says it was removed" \
  grep -qF "the sweep lock $LOCK was a file, not a lock directory; removed it and took the lock" "$T/link.txt"
check "dangling link lock: the repository was examined" test -s "$LSOF_CALLS"
check "dangling link lock: the session sweep ends with status=0" grep -q 'session sweep ended .* status=0$' "$T/link.txt"
check "dangling link lock: it is not a link afterwards" test ! -L "$LOCK"
: > "$T/probe.file"
check "lock: the probe says a file is not held (status 1)" test "$(lockfn _cc_wj_lock_live "$T/probe.file")" = rc=1
rm -f "${T:?}/probe.file"
check "lock: the heartbeat does not create a lock that is gone" \
  bash -c 'source "$1" >/dev/null 2>&1; _cc_wj_lock_touch "$2"; [ ! -e "$2" ]' _ "$WJ" "$T/gone.lock"
# A live holder is still deferred to.
sleep 600 </dev/null >/dev/null 2>&1 &
holder3=$!; pids="$pids $holder3"
exec_settled "$holder3"
mkdir "$LOCK"; echo "$holder3" > "$LOCK/pid"; ps -o command= -p "$holder3" > "$LOCK/cmd"
: > "$LSOF_CALLS"
session_sweep "$T/held2.txt" >/dev/null
check "live directory lock: still deferred to" grep -qF "holds $LOCK; deferred to it and removed nothing in this repository" "$T/held2.txt"
check "live directory lock: nothing was examined" test ! -s "$LSOF_CALLS"
kill "$holder3" 2>/dev/null; wait "$holder3" 2>/dev/null
rm -f "${LOCK:?}/pid" "${LOCK:?}/cmd"; rmdir "$LOCK"

# A symlink to a directory with a live holder is not a holder: the link goes, the target stays.
sleep 600 </dev/null >/dev/null 2>&1 &
holder4=$!; pids="$pids $holder4"
exec_settled "$holder4"
mkdir "$T/target.lock"; echo "$holder4" > "$T/target.lock/pid"; ps -o command= -p "$holder4" > "$T/target.lock/cmd"
ln -s "$T/target.lock" "$LOCK"
check "link to a live lock directory: the probe says not held (status 1)" test "$(lockfn _cc_wj_lock_live "$LOCK")" = rc=1
: > "$LSOF_CALLS"
session_sweep "$T/livelink.txt" >/dev/null
refute "link to a live lock directory: the sweep does not defer" grep -qF 'deferred to it' "$T/livelink.txt"
check "link to a live lock directory: the repository was examined" test -s "$LSOF_CALLS"
check "link to a live lock directory: the target is untouched" test "$(cat "$T/target.lock/pid")" = "$holder4"
kill "$holder4" 2>/dev/null; wait "$holder4" 2>/dev/null
rm -f "${T:?}/target.lock/pid" "${T:?}/target.lock/cmd"; rmdir "$T/target.lock"

# ─── B: a record being rewritten is read once more ────────────────────────────

# A live process whose command line carries the session id, so a readable record binds to it, and
# a transcript for that id in the project directory of its cwd. $2 is `whole` or `torn`: a torn
# record stops before its cwd, as a half-written one does, and its raw text names no tree.
mkrec() { # <n> <whole|torn> -> sets REC_PID, REC_FILE
  local sid="0000aaaa-0000-4000-8000-00000000000$1" dir
  python3 -c 'import time; time.sleep(600)' "$sid" </dev/null >/dev/null 2>&1 &
  REC_PID=$!; pids="$pids $REC_PID"
  local i=0
  while [ "$i" -lt 200 ] && ! ps -o command= -p "$REC_PID" 2>/dev/null | grep -qF "$sid"; do i=$((i + 1)); sleep 0.05; done
  REC_FILE="$SESSIONS/$REC_PID.json"
  if [ "$2" = whole ]; then
    printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$REC_PID" "$sid" "$T/wt-A" > "$REC_FILE"
  else
    printf '{"pid":%s,"sessionId":"%s",' "$REC_PID" "$sid" > "$REC_FILE"
  fi
  dir="$PROJECTS/$(printf '%s' "$T/wt-A" | LC_ALL=C sed 's/[^A-Za-z0-9]/-/g')"
  mkdir -p "$dir"
  printf '{"type":"user","cwd":"%s","message":{"role":"user","content":"go"}}\n' "$T/wt-A" > "$dir/$sid.jsonl"
}

scan() { # prints "<elapsed> <unknown rows> <claims> <settles>"
  PATH="$STUBS:$PATH" SCAN_ERR="$T/scan.err" bash -c '
    source "$1" >/dev/null 2>&1
    _CC_WJ_ACTIVE_CLAIMS=""; _CC_WJ_ACTIVE_TRANSCRIPTS=""; _CC_WJ_ACTIVE_ERROR=""; _CC_WJ_ACTIVE_NAMES=""
    _CC_WJ_UNKNOWN=""; _CC_WJ_UNKNOWN_ERRORS=""; _CC_WJ_RECORD_SETTLES=0
    s="$(date +%s)"
    _cc_wj_scan_claude_sessions >/dev/null 2>"$SCAN_ERR"
    e="$(( $(date +%s) - s ))"
    printf "%s %s %s %s\n" "$e" "$(printf "%s" "$_CC_WJ_UNKNOWN_ERRORS" | grep -c .)" \
      "$(printf "%s" "$_CC_WJ_ACTIVE_CLAIMS" | grep -c .)" "$_CC_WJ_RECORD_SETTLES"' _ "$WJ"
}

# One in-scan read per record, so the second read is the settle read.
export CC_WJ_RECORD_READS=1

mkrec 1 whole
: > "$JQ_CALLS"; : > "$SLEEP_CALLS"
out="$(BREAK_FILES="$REC_FILE" BREAK_FIRST=1 scan)"
read -r el unk claims settles <<< "$out"
check "B torn once: the record was read a second time" test "$(grep -c . "$JQ_CALLS")" -ge 2
check "B torn once: it is no unknown record" test "$unk" -eq 0
check "B torn once: its cwd claim was made" test "$claims" -eq 1
check "B torn once: one settle was used" test "$settles" -eq 1
check "B torn once: the settle wait is one sleep of a second" test "$(grep -c . "$SLEEP_CALLS")" -eq 1
kill "$REC_PID" 2>/dev/null; rm -f "$REC_FILE" "$REC_FILE.reads"

mkrec 2 torn
: > "$JQ_CALLS"
out="$(BREAK_FILES="$REC_FILE" BREAK_FIRST=all scan)"
read -r el unk claims settles <<< "$out"
check "B torn for good: read twice, then given up" test "$(grep -c . "$JQ_CALLS")" -eq 2
check "B torn for good: it is an unknown record, as before" test "$unk" -eq 1
check "B torn for good: no claim was made" test "$claims" -eq 0
kill "$REC_PID" 2>/dev/null; rm -f "$REC_FILE" "$REC_FILE.reads"

# Seven broken records: five settle reads, so 7 + 5 reads and an unchanged outcome (all unknown).
files=""
for n in 3 4 5 6 7 8 9; do
  mkrec "$n" torn; files="$files$REC_FILE"$'\n'
done
: > "$JQ_CALLS"; : > "$SLEEP_CALLS"
out="$(SLEEP_FAST=1 BREAK_FILES="${files%$'\n'}" BREAK_FIRST=all scan)"
read -r el unk claims settles <<< "$out"
check "B bound: five settle reads, not seven" test "$settles" -eq 5
check "B bound: 7 first reads and 5 settle reads" test "$(grep -c . "$JQ_CALLS")" -eq 12
check "B bound: every broken record is still unknown" test "$unk" -eq 7
check "B bound: five sleeps of a second" test "$(grep -c . "$SLEEP_CALLS")" -eq 5

# ─── The trim path: the settle is not paid inside a command substitution ──────
#
# The apply-mode trim asks `_cc_wj_trim_regenerable` once per worktree inside $(...), and that
# function rescans the sessions before it removes a cache. A counter changed there is lost with the
# subshell, so each tree would pay the wait again. One torn record, four trees with a cache: the
# sweep's own scan settles once, and the four trims settle none.
for f in "$SESSIONS"/*.json; do rm -f "$f" "$f.reads"; done
printf 'node_modules/\n' > "$PRIMARY/.gitignore"
G -C "$PRIMARY" add .gitignore; G -C "$PRIMARY" commit -qm ignore; G -C "$PRIMARY" push -q origin main
for n in 1 2 3 4; do
  G -C "$PRIMARY" worktree add -q -b "T$n" "$T/wt-T$n" main
  mkdir -p "$T/wt-T$n/node_modules"; echo x > "$T/wt-T$n/node_modules/x"
  find "$T/wt-T$n" "$(git -C "$T/wt-T$n" rev-parse --absolute-git-dir)" -exec touch -t 202001010000 {} +
done
mkrec 20 torn
TORN_FILE="$REC_FILE"
: > "$JQ_CALLS"; : > "$SLEEP_CALLS"; : > "$T/trim-results"
trim_out="$(SLEEP_FAST=1 BREAK_FILES="$TORN_FILE" BREAK_FIRST=all HOLDERS_OK=1 PID_CWD="$T/wt-A" T="$T" PATH="$STUBS:$PATH" bash -c '
  source "$1" >/dev/null 2>&1
  work="$(mktemp -d "${TMPDIR:-/tmp}/cc-wj.XXXXXX")"
  LSOF_OK=yes; ACTIVE_OK=yes; _CC_WJ_RECORD_SETTLES=0; _CC_WJ_UNKNOWN_ERRORS=""
  _cc_wj_scan_holders "$work" >/dev/null 2>&1
  _cc_wj_scan_active_sessions 0 >/dev/null 2>&1
  settles_after_scan="$_CC_WJ_RECORD_SETTLES"
  for n in 1 2 3 4; do
    r="$(_cc_wj_trim_regenerable "$T/wt-T$n" "$work" 1 0 "" 2>&1)"
    printf "%s\n" "$r" | grep -E "KEEP|TRIM_CANDIDATE|TRIM_RESULT|kept" | tr "\n" " " >> "$T/trim-results"
    echo >> "$T/trim-results"
  done
  printf "%s %s\n" "$settles_after_scan" "$_CC_WJ_RECORD_SETTLES"
  _cc_wj_remove_private_temp "$work"' _ "$WJ" 2>&1)"
read -r settles_scan settles_end <<< "$trim_out"
check "trim: all four trees were trimmed through the rescan" test "$(grep -c 'trimmed=1' "$T/trim-results")" -eq 4
check "trim: the sweep's own scan settled once" test "$settles_scan" -eq 1
check "trim: the four trims settled none, so the count stays at one" test "$settles_end" -eq 1
check "trim: one sleep of a second in all" test "$(grep -c . "$SLEEP_CALLS")" -eq 1
check "trim: 2 reads for the sweep's scan, 1 for each of the four trims" test "$(grep -c . "$JQ_CALLS")" -eq 6

# ─── find exits non-zero with output: a partial listing is used ───────────────

FSTUBS="$T/fstubs"; mkdir -p "$FSTUBS"
REAL_FIND="$(command -v find)"; export REAL_FIND
cat > "$FSTUBS/find" <<'STUB'
#!/usr/bin/env bash
"$REAL_FIND" "$@"
[ -z "${FIND_ERR:-}" ] || echo "$FIND_ERR" >&2
[ -z "${FIND_FAIL:-}" ] || exit 1
STUB
chmod +x "$FSTUBS/find"
FP="$T/find-projects"; mkdir -p "$FP/d"
printf '{"type":"user"}\n' > "$FP/d/0000bbbb-0000-4000-8000-000000000001.jsonl"
recent() { # <FIND_FAIL value> -> "<rc> [<error>]"
  FIND_FAIL="$1" FIND_ERR="${2:-}" CC_WJ_CLAUDE_PROJECTS="$FP" PATH="$FSTUBS:$STUBS:$PATH" bash -c '
    source "$1" >/dev/null 2>&1
    _CC_WJ_ACTIVE_ERROR=""; _CC_WJ_RECENT_CLAIMS=""; _CC_WJ_RECENT_TRANSCRIPTS=""
    _cc_wj_scan_claude_recent 1 >/dev/null 2>&1; rc=$?
    printf "%s [%s]\n" "$rc" "$_CC_WJ_ACTIVE_ERROR"' _ "$WJ"
}
check "find partial: exit 1 with output and only vanished-file errors is used" \
  test "$(recent 1 'find: /x/y.jsonl: No such file or directory')" = "0 []"
check "find partial: Permission denied is the listing failure" \
  bash -c 'case "$1" in "1 [the recent Claude transcript registry"*"could not be listed]") exit 0;; *) exit 1;; esac' _ "$(recent 1 'find: /x/sub: Permission denied')"
check "find partial: exit 1 with output and no stderr line is the listing failure" \
  bash -c 'case "$1" in "1 [the recent Claude transcript registry"*"could not be listed]") exit 0;; *) exit 1;; esac' _ "$(recent 1)"
printf '#!/usr/bin/env bash\nexit 1\n' > "$FSTUBS/find"
check "find failed with no output: the registry could not be listed, as before" \
  bash -c 'case "$1" in "1 [the recent Claude transcript registry"*"could not be listed]") exit 0;; *) exit 1;; esac' _ "$(recent 1)"

# ─── C: the host lock yields one way (stima-api#13464) ──────────────────────
#
# A run over every repository takes worktree-janitor-sweep.lock and yields only to another such run,
# so a SessionEnd sweep never starves the hourly sweep or its pressure trim. A run given --repo takes
# the lock of its own scope and yields to a run of that scope, as before; and it also ends when a live
# run over every repository holds that run's lock, which covers its repositories (on 2026-12-18 a
# scheduled sweep ran beside two SessionEnd sweeps and took 1,804 s where each took 389 s).
# The first run is a real janitor, parked inside its machine-wide process scan by an lsof that waits
# while $C_GATE exists, so it holds its lock for as long as the test needs.
# Its own state and empty session registries: section B leaves records that cannot be parsed.
C_STATE="$T/c-state"; mkdir -p "$C_STATE" "$T/c-sessions" "$T/c-projects"
C_GATE="$T/c-gate"; C_PARKED="$T/c-parked"; C_CALLS="$T/c-lsof-calls"; export C_GATE C_PARKED C_CALLS
CSTUBS="$T/cstubs"; mkdir -p "$CSTUBS"
cat > "$CSTUBS/lsof" <<'STUB'
#!/usr/bin/env bash
if [ -n "${C_PARK:-}" ]; then
  : > "$C_PARKED"
  while [ -e "$C_GATE" ]; do /bin/sleep 0.1; done
else
  echo x >> "$C_CALLS"
fi
case " $* " in
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *) printf 'p1\nn/dev/null\n' ;;
esac
STUB
chmod +x "$CSTUBS/lsof"
# A second repository, for a --repo run of another scope.
G init -q --bare "$T/origin2.git" -b main
G clone -q "$T/origin2.git" "$T/primary2" 2>/dev/null
echo init > "$T/primary2/README.md"; G -C "$T/primary2" add README.md
G -C "$T/primary2" commit -qm init; G -C "$T/primary2" push -q origin main
C_ALL="$C_STATE/worktree-janitor-sweep.lock"
C_ONE="$C_STATE/worktree-janitor-sweep-$(printf '%s' " $PRIMARY" | cksum | cut -d' ' -f1).lock"
cj() { # <stdout file> <args...>: one janitor run against this fixture
  local out="$1"; shift
  CC_WJ_STATE_DIR="$C_STATE" CC_WJ_CLAUDE_SESSIONS="$T/c-sessions" CC_WJ_CLAUDE_PROJECTS="$T/c-projects" \
    PATH="$CSTUBS:$STUBS:$PATH" bash "$WJ" "$@" > "$out" 2>&1 </dev/null
}
c_park() { # <args...>: start a parked first run in the background; sets C_FIRST
  : > "$C_GATE"; rm -f "${C_PARKED:?}"
  C_PARK=1 cj "$T/c-first.txt" "$@" &
  C_FIRST=$!; pids="$pids $C_FIRST"
  local i=0
  while [ "$i" -lt 300 ] && [ ! -e "$C_PARKED" ]; do i=$((i + 1)); /bin/sleep 0.05; done
}
c_release() { rm -f "${C_GATE:?}"; wait "$C_FIRST" 2>/dev/null; }
c_tree() { G -C "$1" worktree add -q -b "$2" "$T/wt-$2" main; } # <primary> <name>: a landed clean tree
c_defer_ok() { # <name> <stdout file> <rc> <lock> <scope words>: ended at once, status 0, one line, no tree touched
  local name="$1" out="$2" rc="$3" lock="$4" words="$5" holder
  holder="$(cat "$lock/pid" 2>/dev/null)"
  check "$name: status 0" test "$rc" -eq 0
  check "$name: exactly one line names the running sweep's pid and how long it has run" \
    test "$(grep -cE "^worktree-janitor: another worktree-janitor sweep \(pid ${holder:-none}, running [0-9]+s\) holds $lock; deferred to it and removed nothing $words$" "$out")" -eq 1
  check "$name: no process scan ran" test ! -s "$C_CALLS"
  refute "$name: no tree was examined" grep -q 'WORKTREE\|Summary:' "$out"
}
c_ran() { # <name> <stdout file> <rc> <removed tree>: not stopped by the host lock; scanned and removed
  check "$1: status 0, scanned, no host-lock defer line, and removed $4" \
    bash -c '[ "$1" -eq 0 ] && [ -s "$2" ] && ! grep -q "deferred to it and removed nothing on this host" "$3" && [ ! -e "$4" ]' \
      _ "$3" "$C_CALLS" "$2" "$T/wt-$4"
}

# (a) A run over every repository is live; a --repo run and a SessionEnd sweep of its repository end.
c_tree "$PRIMARY" Ca
CC_WJ_SCHEDULE_APPLY=1 c_park --scheduled
check "C(a) setup: the run over every repository is parked in its scan, holding its lock" test -e "$C_PARKED" -a -d "$C_ALL"
: > "$C_CALLS"; rc=0; t0=$SECONDS
cj "$T/c-a.txt" --repo "$PRIMARY" --apply || rc=$?
c_defer_ok "C(a) --repo beside a run over every repository" "$T/c-a.txt" "$rc" "$C_ALL" \
  "on this host: a run over every repository covers these"
check "C(a) it ended at once (under 10 s)" test $((SECONDS - t0)) -lt 10
check "C(a) and left the tree" test -d "$T/wt-Ca"
check "C(a) and took no lock of its own scope" test ! -e "$C_ONE"
: > "$C_CALLS"
CC_WJ_DETACHED=1 CC_WJ_SESSION_DIR="$PRIMARY" CC_WJ_SESSION_APPLY=1 CC_WJ_HARNESS=claude \
  cj "$T/c-a-session.txt" --session; rc=$?
c_defer_ok "C(a) SessionEnd sweep beside a run over every repository" "$T/c-a-session.txt" "$rc" "$C_ALL" \
  "on this host: a run over every repository covers these"
: > "$C_CALLS"
cj "$T/c-a-report.txt" --repo "$PRIMARY"
check "C(a) a report run beside it still scans and judges" \
  bash -c '[ -s "$1" ] && grep -q "WORKTREE  $3" "$2"' _ "$C_CALLS" "$T/c-a-report.txt" "$T/wt-Ca"
c_release
check "C(a) the run over every repository released its lock when it ended" test ! -e "$C_ALL"

# (b) A --repo run is live; a run over every repository starts and runs (it is never starved).
c_tree "$T/primary2" Cb
c_park --repo "$PRIMARY" --apply
check "C(b) setup: the --repo run is parked in its scan, holding its scope's lock" test -e "$C_PARKED" -a -d "$C_ONE"
: > "$C_CALLS"; rc=0
CC_WJ_SCHEDULE_APPLY=1 cj "$T/c-b.txt" --scheduled || rc=$?
c_ran "C(b) the hourly sweep beside a --repo run" "$T/c-b.txt" "$rc" Cb
check "C(b) its record ends with status=0" grep -q 'scheduled sweep ended .* status=0$' "$T/c-b.txt"
check "C(b) and it released its lock" test ! -e "$C_ALL"

# (c) Beside that --repo run: a --repo run of another scope runs; one of the same scope yields.
c_tree "$T/primary2" Cc
: > "$C_CALLS"; rc=0
cj "$T/c-c-other.txt" --repo "$T/primary2" --apply || rc=$?
c_ran "C(c) a --repo run of another scope" "$T/c-c-other.txt" "$rc" Cc
: > "$C_CALLS"; rc=0
cj "$T/c-c-same.txt" --repo "$PRIMARY" --apply || rc=$?
c_defer_ok "C(c) a --repo run of the same scope" "$T/c-c-same.txt" "$rc" "$C_ONE" "on this host"
c_release
check "C(c) the --repo run released its lock when it ended" test ! -e "$C_ONE"

# (d) A run over every repository died holding its lock: a --repo run is not stopped, and the next
# run over every repository is not stopped either.
/bin/sleep 600 </dev/null >/dev/null 2>&1 &
c_dead=$!; pids="$pids $c_dead"
i=0; while [ "$i" -lt 200 ] && ! ps -o command= -p "$c_dead" 2>/dev/null | grep -q 'sleep 600'; do i=$((i + 1)); /bin/sleep 0.05; done
mkdir "$C_ALL"; echo "$c_dead" > "$C_ALL/pid"; ps -o command= -p "$c_dead" > "$C_ALL/cmd"
kill "$c_dead" 2>/dev/null; wait "$c_dead" 2>/dev/null
c_tree "$PRIMARY" Cd1
: > "$C_CALLS"; rc=0
cj "$T/c-d-repo.txt" --repo "$PRIMARY" --apply || rc=$?
c_ran "C(d) a --repo run beside a dead holder of the all-repository lock" "$T/c-d-repo.txt" "$rc" Cd1
check "C(d) and released its own lock" test ! -e "$C_ONE"
c_tree "$PRIMARY" Cd2
: > "$C_CALLS"; rc=0
CC_WJ_SCHEDULE_APPLY=1 cj "$T/c-d-all.txt" --scheduled || rc=$?
c_ran "C(d) the next run over every repository" "$T/c-d-all.txt" "$rc" Cd2
check "C(d) and the all-repository lock is released afterwards" test ! -e "$C_ALL"

if [ "$failures" -eq 0 ]; then echo "# all passed"; else echo "# $failures failed"; fi
[ "$failures" -eq 0 ]
