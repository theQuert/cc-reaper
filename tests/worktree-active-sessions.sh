#!/usr/bin/env bash
# Shared Claude/Codex worktree activity claims and scheduling policy.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py  # the real runner reaps real VMs (stima-api#8631)

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"
TMP_ROOT="$(mktemp -d)"
trap 'jobs -p | xargs kill 2>/dev/null || true; rm -rf "$TMP_ROOT"' EXIT
failures=0

ok() { printf 'ok - %s\n' "$1"; }
bad() { printf 'not ok - %s\n' "$1"; failures=$((failures + 1)); }
check() { local name=$1; shift; if "$@"; then ok "$name"; else bad "$name"; fi; }

BIN="$TMP_ROOT/bin"
mkdir -p "$BIN"
LSOF_CWD_FILE="$TMP_ROOT/lsof-cwd"
LSOF_OPEN_FILE="$TMP_ROOT/lsof-open"
LSOF_LOCK_FILE="$TMP_ROOT/lsof-lock"
LSOF_LOCK_CALLS="$TMP_ROOT/lsof-lock-calls"
export LSOF_CWD_FILE LSOF_OPEN_FILE LSOF_LOCK_FILE LSOF_LOCK_CALLS

cat > "$BIN/lsof" <<'STUB'
#!/usr/bin/env bash
if [ -n "${LSOF_SLEEP_MARKER:-}" ]; then
  : > "$LSOF_SLEEP_MARKER"
  sleep "${LSOF_SLEEP_SECONDS:-2}"
fi
case " $* " in
  *" +D "*)
    printf 'x\n' >> "$LSOF_LOCK_CALLS"
    if [ -z "${LSOF_LOCK_AFTER:-}" ] ||
       [ "$(wc -l < "$LSOF_LOCK_CALLS")" -ge "$LSOF_LOCK_AFTER" ]; then
      cat "$LSOF_LOCK_FILE"
    fi
    ;;
  *" -d cwd "*) cat "$LSOF_CWD_FILE" ;;
  *".lock"*)
    if [ "${LSOF_EXACT_CLOSED:-}" = 1 ]; then
      if [ -n "${LSOF_EXACT_CLOSED_HOOK:-}" ] && [ ! -e "${LSOF_EXACT_CLOSED_HOOK}.done" ]; then
        bash "$LSOF_EXACT_CLOSED_HOOK"
        : > "${LSOF_EXACT_CLOSED_HOOK}.done"
      fi
      exit 1
    fi
    cat "$LSOF_OPEN_FILE"
    ;;
  *) cat "$LSOF_OPEN_FILE" ;;
esac
exit 0
STUB
chmod +x "$BIN/lsof"

cat > "$BIN/gh" <<'STUB'
#!/usr/bin/env bash
exit 1
STUB
chmod +x "$BIN/gh"

reset_lsof() {
  printf 'p1\nn/\n' > "$LSOF_CWD_FILE"
  printf 'p1\nn/dev/null\n' > "$LSOF_OPEN_FILE"
  : > "$LSOF_LOCK_FILE"
  : > "$LSOF_LOCK_CALLS"
  unset LSOF_LOCK_AFTER
}

new_fixture() {
  local name=$1
  CASE="$TMP_ROOT/$name"
  ORIGIN="$CASE/origin.git"
  PRIMARY="$CASE/primary"
  WT="$CASE/worktree"
  CLAUDE_SESSIONS="$CASE/claude-sessions"
  CLAUDE_PROJECTS="$CASE/claude-projects"
  CODEX_LOCKS="$CASE/codex-locks"
  CODEX_SESSIONS="$CASE/codex-sessions"
  CODEX_STATE="$CASE/codex.sqlite"
  mkdir -p "$CASE" "$CLAUDE_SESSIONS" "$CLAUDE_PROJECTS" "$CODEX_LOCKS" "$CODEX_SESSIONS"
  git init --bare -q -b main "$ORIGIN"
  git clone -q "$ORIGIN" "$PRIMARY"
  git -C "$PRIMARY" config user.email test@example.com
  git -C "$PRIMARY" config user.name Test
  printf 'base\n' > "$PRIMARY/README.md"
  git -C "$PRIMARY" add README.md
  git -C "$PRIMARY" commit -qm base
  git -C "$PRIMARY" push -q origin main
  git -C "$PRIMARY" worktree add -q -b task "$WT" origin/main
  reset_lsof
}

age_worktree() {
  local hours=$1 target="${2:-$WT}" stamp gd
  stamp="$(date -v-"${hours}"H '+%Y%m%d%H%M.%S' 2>/dev/null ||
           date -d "${hours} hours ago" '+%Y%m%d%H%M.%S')"
  find -H "$target" -exec touch -t "$stamp" {} +
  gd="$(git -C "$target" rev-parse --absolute-git-dir)"
  [ ! -e "$gd/HEAD" ] || touch -t "$stamp" "$gd/HEAD"
  [ ! -e "$gd/index" ] || touch -t "$stamp" "$gd/index"
  [ ! -d "$gd/logs" ] || find "$gd/logs" -exec touch -t "$stamp" {} +
}

run_wj() {
  PATH="$BIN:$PATH" CC_WJ_CONFIG="$CASE/no-config" CC_WJ_LOG="$CASE/wj.log" \
    CC_WJ_STATE_DIR="$CASE/state" CC_WJ_CLAUDE_SESSIONS="$CLAUDE_SESSIONS" \
    CC_WJ_CLAUDE_PROJECTS="$CLAUDE_PROJECTS" CC_WJ_CODEX_LOCKS="$CODEX_LOCKS" \
    CC_WJ_CODEX_SESSIONS="$CODEX_SESSIONS" CC_WJ_CODEX_STATE_DB="$CODEX_STATE" \
    CC_WJ_NOTIFY_MIN_GB=999999 CC_WJ_PRESSURE_FREE_GB="${CC_WJ_PRESSURE_FREE_GB:-off}" \
    CODEX_THREAD_ID="${CODEX_THREAD_ID:-}" CLAUDE_CODE_SESSION_ID="${CLAUDE_CODE_SESSION_ID:-}" \
    bash "$WJ" --repo "$PRIMARY" "$@"
}

make_codex_state() {
  sqlite3 "$CODEX_STATE" 'create table threads (id text primary key, cwd text not null, rollout_path text not null, updated_at integer not null default 0, archived integer not null default 0, archived_at integer);'
}

GNU_BIN="$TMP_ROOT/gnu-bin"
mkdir -p "$GNU_BIN"
cat > "$GNU_BIN/stat" <<'STUB'
#!/usr/bin/env bash
if [ "$1" = -f ]; then
  printf '  File: "%s"\n' "$3"
  exit 1
fi
if [ "$1" = -c ] && [ "$2" = %Y ]; then
  printf '1234567890\n'
  exit 0
fi
exit 1
STUB
chmod +x "$GNU_BIN/stat"
mtime_fixture="$TMP_ROOT/mtime-fixture"
: > "$mtime_fixture"
portable_mtime="$(PATH="$GNU_BIN:$PATH" CC_WJ_CONFIG="$TMP_ROOT/no-config" bash -c \
  'source "$1"; _cc_wj_mtime_epoch "$2"' _ "$WJ" "$mtime_fixture" 2>/dev/null || true)"
check "GNU stat fallback returns only the numeric modification epoch" test "$portable_mtime" = 1234567890

# The policy belongs to cc-reaper and is two days even when no harness exports anything.
default_idle="$(CC_WJ_CONFIG="$TMP_ROOT/no-config" bash -c \
  'source "$1"; unset CC_WJ_IDLE_HOURS; _cc_wj_idle_hours' _ "$WJ" 2>/dev/null || true)"
check "default idle window is 48 hours" test "$default_idle" = 48
default_session_grace="$(CC_WJ_CONFIG="$TMP_ROOT/no-config" bash -c \
  'source "$1"; unset CC_WJ_SESSION_GRACE_HOURS; _cc_wj_session_grace_hours' _ "$WJ" 2>/dev/null || true)"
check "default recent-session grace is 48 hours" test "$default_session_grace" = 48
explicit_idle="$(CC_WJ_IDLE_HOURS=7 CC_WJ_CONFIG="$ROOT_DIR/config/worktree-janitor.conf" bash -c \
  'source "$1"; _cc_wj_idle_hours' _ "$WJ" 2>/dev/null || true)"
check "an explicit one-shot idle window overrides the installed policy" test "$explicit_idle" = 7

# A removable candidate stops at the first matching recent transcript. The local state
# can contain hundreds of rows, so newest-first is both the likely match and the bounded
# path for an archive/update that just created the lease.
new_fixture codex-recent-order
make_codex_state
old_tid=11111111-1111-4111-8111-111111111111
new_tid=22222222-2222-4222-8222-222222222222
old_rollout="$CASE/old.jsonl"; : > "$old_rollout"
new_rollout="$CASE/new.jsonl"; : > "$new_rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at) values ('$old_tid','$PRIMARY','$old_rollout',$((now - 300)));"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at) values ('$new_tid','$PRIMARY','$new_rollout',$now);"
order_log="$CASE/order.log"
CC_WJ_CONFIG="$CASE/no-config" CC_WJ_CODEX_STATE_DB="$CODEX_STATE" ORDER_LOG="$order_log" \
  bash -c '
    source "$1"
    _cc_wj_active_has_id() { return 1; }
    _cc_wj_recent_add_transcript() { printf "%s\n" "$2" >> "$ORDER_LOG"; }
    _cc_wj_recent_add_claim() { :; }
    _cc_wj_claim_cwd() { printf "%s\n" "$1"; }
    _cc_wj_scan_codex_recent 48
  ' _ "$WJ"
check "recent Codex tasks are evaluated newest-first" \
  test "$(head -n 1 "$order_log")" = "$new_tid"

new_fixture no-linked-network
git -C "$PRIMARY" worktree remove "$WT"
git -C "$PRIMARY" remote set-url origin http://127.0.0.1:9/unreachable.git
out="$(run_wj 2>&1)"
case "$out" in
  *'could not be fetched'*) bad "a repository with no linked worktree is not fetched" ;;
  *) ok "a repository with no linked worktree is not fetched" ;;
esac

new_fixture landed-query
printf 'same result\n' > "$WT/result.txt"
git -C "$WT" add result.txt
git -C "$WT" commit -qm task-result
printf 'same result\n' > "$PRIMARY/result.txt"
git -C "$PRIMARY" add result.txt
git -C "$PRIMARY" commit -qm squash-result
git -C "$PRIMARY" push -q origin main
query="$(PATH="$BIN:$PATH" CC_WJ_CONFIG="$CASE/no-config" bash "$WJ" --landed "$WT")"
check "the shared landed query recognizes squash-equivalent content" test "$query" = content

new_fixture default-window
age_worktree 24
out="$(run_wj --apply 2>&1)"
check "a landed worktree younger than 48 hours is kept" test -d "$WT"
case "$out" in
  *'KEEP(recent-activity)'*) ok "the report names the 48-hour recent-activity gate" ;;
  *) bad "the report names the 48-hour recent-activity gate" ;;
esac

new_fixture old-window
age_worktree 72
run_wj --apply >/dev/null 2>&1
check "a landed finished worktree older than 48 hours is removed" test ! -d "$WT"

new_fixture claude-live
age_worktree 72
sid=11111111-2222-4333-8444-555555555555
python3 -c 'import time; time.sleep(120)' "$sid" </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$claude_pid" "$sid" "$WT" > "$CLAUDE_SESSIONS/$claude_pid.json"
mkdir -p "$CLAUDE_PROJECTS/project"
: > "$CLAUDE_PROJECTS/project/$sid.jsonl"
out="$(run_wj --apply 2>&1)"
check "a verified live Claude cwd claim keeps its worktree" test -d "$WT"
case "$out" in *'active Claude'*) ok "the Claude keep reason is visible" ;; *) bad "the Claude keep reason is visible" ;; esac
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

new_fixture claude-stale
age_worktree 72
sid=aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":"Mon Jan  1 00:00:00 2001"}\n' "$$" "$sid" "$WT" > "$CLAUDE_SESSIONS/$$.json"
run_wj --apply >/dev/null 2>&1
check "a reused Claude PID record does not pin a worktree" test ! -d "$WT"

# stima-api#8774: a live `claude` started as `claude --dangerously-skip-permissions` has no session
# id on its command line. The record's procStart (UTC, ps lstart) binds it to the process instead.
new_fixture claude-no-sid-on-cmdline-bound-by-procstart
age_worktree 72
sid=cdcdcdcd-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' --dangerously-skip-permissions </dev/null >/dev/null 2>&1 & claude_pid=$!
sleep 0.3
proc_start="$(TZ=UTC LC_ALL=C ps -p "$claude_pid" -o lstart= | awk '{$1=$1} 1')"
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":"%s","kind":"interactive"}\n' "$claude_pid" "$sid" "$WT" "$proc_start" > "$CLAUDE_SESSIONS/$claude_pid.json"
mkdir -p "$CLAUDE_PROJECTS/project"
: > "$CLAUDE_PROJECTS/project/$sid.jsonl"
claims="$(run_wj --claims "$WT" 2>&1)"
case "$claims" in *'LIVE'*'Claude'*"$sid"*) ok "--claims reports a no-session-id Claude process LIVE" ;; *) bad "--claims reports a no-session-id Claude process LIVE"; printf '# claims output: %s\n' "$claims" ;; esac
run_wj --apply >/dev/null 2>&1
check "a live Claude process without its session id on the command line keeps its worktree" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

new_fixture claude-no-sid-on-cmdline-reused-pid
age_worktree 72
sid=cdcdcdcd-bbbb-4ccc-8ddd-eeeeeeeeeeee
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":"Mon Jan  1 00:00:00 2001"}\n' "$$" "$sid" "$WT" > "$CLAUDE_SESSIONS/$$.json"
run_wj --apply >/dev/null 2>&1
check "a record whose procStart is another process's start does not pin a worktree" test ! -d "$WT"

new_fixture claude-no-sid-on-cmdline-unknown-binding
age_worktree 72
sid=cdcdcdcd-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' --dangerously-skip-permissions </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$claude_pid" "$sid" "$WT" > "$CLAUDE_SESSIONS/$claude_pid.json"
run_wj --apply >/dev/null 2>&1
check "a live record with no procStart and no id on the command line counts as in use" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

new_fixture claude-no-sid-on-cmdline-epoch-procstart
age_worktree 72
sid=cdcdcdcd-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' --dangerously-skip-permissions </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":1794550400}\n' "$claude_pid" "$sid" "$WT" > "$CLAUDE_SESSIONS/$claude_pid.json"
run_wj --apply >/dev/null 2>&1
check "a procStart in a shape ps cannot be compared to stays in use, not reclaimed" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

new_fixture claude-no-sid-on-cmdline-zero-padded-procstart
age_worktree 72
sid=cdcdcdcd-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' --dangerously-skip-permissions </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":"Mon Nov 03 09:44:51 2026"}\n' "$claude_pid" "$sid" "$WT" > "$CLAUDE_SESSIONS/$claude_pid.json"
run_wj --apply >/dev/null 2>&1
check "a zero-padded-day procStart is not the lstart shape and stays in use" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

# stima-api#7026: a session started as `claude --resume <dir>/<other-uuid>.jsonl` records a session
# id that has no transcript file of its own (the release-owner background session). Its pid is
# bound to the record by procStart; its transcript is the one its --resume argument names. Mapped,
# it keeps exactly the trees that transcript names. Unmapped, it is `session-unknown` and keeps
# every tree with activity inside the session grace.
# resume_case <bound|reused|unbound> <argv word...> (@PROJ@ stands for the projects directory): a live process with that argv word list and a record bound by
# procStart, in a fixture with an unnamed landed clean tree (WT) and one the resume transcript
# names (NAMED), both active two hours ago. Sets RESUME_OUT (the report), RESUME_TRANSCRIPT, claude_pid.
resume_case() { # <procStart: bound|reused|unbound> <argv word>...
  local mode=$1; shift
  new_fixture "resume-$RESUME_N"; RESUME_N=$((RESUME_N + 1))
  NAMED="$CASE/named"
  git -C "$PRIMARY" worktree add -q -b named "$NAMED" origin/main
  age_worktree 2; age_worktree 2 "$NAMED"
  sid=44060df1-f9ac-47fe-adc9-0480896c5c35
  other=dc4daaea-e7d8-4bbf-804c-8f006e5c980b
  mkdir -p "$CLAUDE_PROJECTS/project"
  RESUME_TRANSCRIPT="$CLAUDE_PROJECTS/project/$other.jsonl"
  printf '{"type":"assistant","message":{"content":[{"type":"tool_use","input":{"workdir":"%s"}}]}}\n' "$NAMED" > "$RESUME_TRANSCRIPT"
  touch -t 200101010000 "$RESUME_TRANSCRIPT"
  set -- "${@//@PROJ@/$CLAUDE_PROJECTS}"
  python3 -c 'import time; time.sleep(120)' "$@" </dev/null >/dev/null 2>&1 & claude_pid=$!
  case "$mode" in
    bound) proc_start="$(TZ=UTC LC_ALL=C ps -p "$claude_pid" -o lstart= | awk '{$1=$1} 1')" ;;
    reused) proc_start="Mon Jan  1 00:00:00 2001" ;;
    unbound) proc_start="" ;;
  esac
  printf '{"pid":%s,"sessionId":"%s","cwd":"%s","procStart":"%s","kind":"bg"}\n' "$claude_pid" "$sid" "$PRIMARY" "$proc_start" > "$CLAUDE_SESSIONS/$claude_pid.json"
  RESUME_OUT="$(CC_WJ_IDLE_HOURS=0 CC_WJ_SESSION_GRACE_HOURS=24 run_wj 2>&1)"
  kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true
}
# The report block of the worktree at path $1.
resume_block() { printf '%s\n' "$RESUME_OUT" | awk -v tail="/${1##*/}" '/^  WORKTREE  / { on = (substr($0, length($0) - length(tail) + 1) == tail) } on'; }
RESUME_N=1

resume_case bound --resume "@PROJ@/project/dc4daaea-e7d8-4bbf-804c-8f006e5c980b.jsonl"
if resume_block "$WT" | grep -q 'KEEP(session-unknown'; then bad "resume path, bound by procStart: the tree its transcript does not name is not kept by the unknown fallback"; printf '%s\n' "$RESUME_OUT" | sed 's/^/# /'; else ok "resume path, bound by procStart: the tree its transcript does not name is not kept by the unknown fallback"; fi
case "$(resume_block "$NAMED")" in *'KEEP(active-session)'*) ok "  and the tree its transcript names is kept as active-session" ;; *) bad "  and the tree its transcript names is kept as active-session" ;; esac
case "$(cat "$CASE/wj.log" 2>/dev/null)" in *'resolved-by=resume-arg'*) ok "  and the log says resolved-by=resume-arg" ;; *) bad "  and the log says resolved-by=resume-arg" ;; esac
case "$RESUME_OUT" in *'did not map to exactly one transcript'*) bad "  and no unknown record is raised" ;; *) ok "  and no unknown record is raised" ;; esac

resume_case bound --resume=dc4daaea-e7d8-4bbf-804c-8f006e5c980b
case "$(resume_block "$NAMED")" in *'KEEP(active-session)'*) ok "--resume=<bare uuid> maps: the named tree is kept as active-session" ;; *) bad "--resume=<bare uuid> maps: the named tree is kept as active-session" ;; esac
if resume_block "$WT" | grep -q 'KEEP(session-unknown'; then bad "  and the unnamed tree is not kept by the unknown fallback"; else ok "  and the unnamed tree is not kept by the unknown fallback"; fi

resume_case bound -r dc4daaea-e7d8-4bbf-804c-8f006e5c980b
case "$(resume_block "$NAMED")" in *'KEEP(active-session)'*) ok "-r <bare uuid> maps: the named tree is kept as active-session" ;; *) bad "-r <bare uuid> maps: the named tree is kept as active-session" ;; esac

resume_case bound --dangerously-skip-permissions
case "$(resume_block "$WT")" in *'KEEP(session-unknown'*) ok "no resume value: unknown, the unnamed recent tree is kept by the fallback" ;; *) bad "no resume value: unknown, the unnamed recent tree is kept by the fallback"; printf '%s\n' "$RESUME_OUT" | sed 's/^/# /' ;; esac
case "$(resume_block "$NAMED")" in *'KEEP(session-unknown'*) ok "  and so is the tree the unresolved transcript would have named" ;; *) bad "  and so is the tree the unresolved transcript would have named" ;; esac

resume_case bound --resume "@PROJ@/project/99999999-e7d8-4bbf-804c-8f006e5c980b.jsonl"
case "$(resume_block "$WT")" in *'KEEP(session-unknown'*) ok "a resume value naming a transcript that does not exist: unknown, the recent tree is kept" ;; *) bad "a resume value naming a transcript that does not exist: unknown, the recent tree is kept" ;; esac

resume_case bound --resume "@PROJ@/other-project/dc4daaea-e7d8-4bbf-804c-8f006e5c980b.jsonl"
case "$(resume_block "$WT")" in *'KEEP(session-unknown'*) ok "a resume path in another directory than the one transcript found: unknown" ;; *) bad "a resume path in another directory than the one transcript found: unknown" ;; esac

resume_case bound --resume dc4daaea-e7d8-4bbf-804c-8f006e5c980b --resume 99999999-e7d8-4bbf-804c-8f006e5c980b
case "$(resume_block "$WT")" in *'KEEP(session-unknown'*) ok "two different resume values: unknown" ;; *) bad "two different resume values: unknown" ;; esac

resume_case unbound --resume "@PROJ@/project/dc4daaea-e7d8-4bbf-804c-8f006e5c980b.jsonl"
case "$(resume_block "$WT")" in *'KEEP(session-unknown'*) ok "no procStart and no id on the command line: not bound, so the resume argument is not read and the tree is kept as unknown" ;; *) bad "no procStart and no id on the command line: not bound, so the resume argument is not read and the tree is kept as unknown" ;; esac

resume_case reused --resume "@PROJ@/project/dc4daaea-e7d8-4bbf-804c-8f006e5c980b.jsonl"
case "$(cat "$CASE/wj.log" 2>/dev/null)" in *'resolved-by=resume-arg'*) bad "pid reuse (procStart mismatch): the resume argument is not trusted" ;; *) ok "pid reuse (procStart mismatch): the resume argument is not trusted" ;; esac
case "$(resume_block "$NAMED")" in *'KEEP(active-session)'*) bad "  and the other process's transcript claims no tree" ;; *) ok "  and the other process's transcript claims no tree" ;; esac

new_fixture claude-historical-tool-workdir
age_worktree 72
sid=abababab-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' "$sid" </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$claude_pid" "$sid" "$PRIMARY" > "$CLAUDE_SESSIONS/$claude_pid.json"
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '{"type":"assistant","message":{"content":[{"type":"tool_use","input":{"workdir":"%s"}}]}}\n' "$WT" > "$transcript"
printf '%s\n' \
  '{"type":"user","message":{"content":"next task"}}' \
  '{"type":"user","message":{"content":"another task"}}' \
  '{"type":"user","message":{"content":"current task"}}' >> "$transcript"
run_wj --apply >/dev/null 2>&1
check "a historical Claude tool call outside the current two user turns does not pin a worktree" test ! -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

# Claude Code writes a compaction summary as a `type: user` record. It is not a turn of the
# person: a session compacted twice still works in the tree it named before that (stima-api#16129).
new_fixture claude-compacted-session
age_worktree 72
sid=adadadad-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' "$sid" </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$claude_pid" "$sid" "$PRIMARY" > "$CLAUDE_SESSIONS/$claude_pid.json"
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
tool_record="$(printf '{"type":"assistant","message":{"content":[{"type":"tool_use","input":{"workdir":"%s"}}]}}' "$WT")"
turn_record='{"type":"user","message":{"content":"go on"}}'
summary_record='{"type":"user","isCompactSummary":true,"message":{"content":"This session is being continued"}}'
summary_parts='{"type":"user","isCompactSummary":true,"message":{"content":[{"type":"text","text":"This session is being continued"}]}}'
printf '%s\n' "$tool_record" "$summary_record" "$turn_record" "$summary_parts" > "$transcript"
run_wj --apply >/dev/null 2>&1
check "two compaction summaries after a Claude tool call do not end its claim on the worktree" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

# 0 named, 1 not named, 2 cannot tell: the parsed read, then the raw read of a transcript
# whose session record could not be parsed.
claude_claim() {
  CC_WJ_CONFIG="$CASE/no-config" bash -c \
    'source "$1"; _cc_wj_transcript_claims_path Claude "$2" "$3"; printf "%s\n" "$?"' _ "$WJ" "$1" "$WT"
}
claude_raw() {
  CC_WJ_CONFIG="$CASE/no-config" bash -c \
    'source "$1"; _cc_wj_unknown_tail_names Claude "$2" "$3"; printf "%s\n" "$?"' _ "$WJ" "$1" "$WT"
}
check "  the parsed window reaches back past both summaries" test "$(claude_claim "$transcript")" = 0
check "  and so does the raw window" test "$(claude_raw "$transcript")" = 0
ended="$CASE/ended.jsonl"
printf '%s\n' "$tool_record" "$turn_record" "$summary_record" "$turn_record" > "$ended"
check "  two turns of the person still end the parsed window" test "$(claude_claim "$ended")" = 1
check "  and the raw one" test "$(claude_raw "$ended")" = 1

# An offset index stored by a janitor that counted the summaries holds a window that begins too
# late. Same file, same size and time, so only its schema tells it apart.
stale_index="$CASE/stale-index"
index_claim() { # <generation>
  CC_WJ_TRANSCRIPT_CACHE_DIR="$CASE/stale-cache-$1" CC_WJ_TRANSCRIPT_INDEX_DIR="$stale_index" claude_claim "$transcript"
}
stale_entry() { # <schema, or keep>: the stored entry with a window that names no tool call
  python3 - "$stale_index" "$1" <<'PY'
import json, pathlib, sys
entries = list(pathlib.Path(sys.argv[1]).glob("*.json"))
if len(entries) != 1:
    raise SystemExit(f"{len(entries)} index entries")
entry = json.loads(entries[0].read_text())
entry["ranges"] = entry["ranges"][:0]
if sys.argv[2] != "keep":
    entry["schema"] = int(sys.argv[2])
entries[0].write_text(json.dumps(entry))
PY
}
check "a stored offset index answers as the transcript does" test "$(index_claim one)" = 0
check "  (the entry can be rewritten)" stale_entry keep
check "  and an entry of this janitor is read back, not rebuilt" test "$(index_claim two)" = 1
check "  (the entry can be rewritten)" stale_entry 2
check "  while one stored by the janitor that counted summaries is built again" test "$(index_claim three)" = 0

new_fixture claude-unlanded-skips-tool-transcript
printf 'unlanded\n' > "$WT/unlanded.txt"
git -C "$WT" add unlanded.txt
git -C "$WT" commit -qm unlanded
age_worktree 72
sid=acacacac-bbbb-4ccc-8ddd-eeeeeeeeeeee
python3 -c 'import time; time.sleep(120)' "$sid" </dev/null >/dev/null 2>&1 & claude_pid=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$claude_pid" "$sid" "$PRIMARY" > "$CLAUDE_SESSIONS/$claude_pid.json"
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '{"path":"%s"\n' "$WT" > "$transcript"
rc=0; out="$(run_wj --apply 2>&1)" || rc=$?
check "an unlanded worktree does not parse active structured transcripts" test "$rc" -eq 0
case "$out" in *'KEEP(unlanded)'*) ok "the cheaper unlanded gate decides before active tool matching" ;; *) bad "the cheaper unlanded gate decides before active tool matching" ;; esac
check "the unlanded worktree remains present" test -d "$WT"
kill "$claude_pid" 2>/dev/null; wait "$claude_pid" 2>/dev/null || true

new_fixture codex-live
age_worktree 72
tid=22222222-3333-7444-8555-666666666666
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/rollout.jsonl"; : > "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$WT','$rollout');"
out="$(run_wj --apply 2>&1)"
check "an open Codex writer claim keeps its worktree" test -d "$WT"
case "$out" in *'active Codex'*) ok "the Codex keep reason is visible" ;; *) bad "the Codex keep reason is visible" ;; esac

new_fixture codex-new-lock-state-race
age_worktree 72
tid=23232323-3333-7444-8555-666666666666
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/racing-rollout.jsonl"; : > "$rollout"
(
  sleep 0.2
  sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$WT','$rollout');"
) &
out="$(run_wj --apply 2>&1)"
check "a fresh Codex lock waits for its state row and keeps the worktree" test -d "$WT"
case "$out" in *'active Codex'*) ok "the fresh-lock retry preserves the mapped keep reason" ;; *) bad "the fresh-lock retry preserves the mapped keep reason" ;; esac

new_fixture codex-old-lock-state-race
age_worktree 72
tid=24242424-3333-7444-8555-666666666666
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
old_stamp="$(date -v-1H '+%Y%m%d%H%M.%S' 2>/dev/null || date -d '1 hour ago' '+%Y%m%d%H%M.%S')"
touch -t "$old_stamp" "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
mkdir -p "$CODEX_SESSIONS/2026/09/19"
rollout="$CODEX_SESSIONS/2026/09/19/rollout-2026-09-19T00-00-00-$tid.jsonl"
printf '{"type":"session_meta","payload":{"id":"%s","cwd":"%s"}}\n' "$tid" "$WT" > "$rollout"
rc=0; out="$(run_wj --apply 2>&1)" || rc=$?
check "an older open Codex lock maps from rollout metadata while its state row lags" test "$rc" -eq 0
check "the rollout-mapped live Codex claim keeps its worktree" test -d "$WT"
case "$out" in *'active Codex'*) ok "the rollout fallback preserves the mapped keep reason" ;; *) bad "the rollout fallback preserves the mapped keep reason" ;; esac

new_fixture codex-stale
age_worktree 72
tid=33333333-4444-7555-8666-777777777777
: > "$CODEX_LOCKS/$tid.lock"
make_codex_state
rollout="$CASE/rollout.jsonl"; : > "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$WT','$rollout');"
run_wj --apply >/dev/null 2>&1
check "an unopened Codex lock file does not pin a worktree" test ! -d "$WT"

new_fixture codex-archived-recent
age_worktree 72
tid=34343434-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/archived-rollout.jsonl"; printf '{"cwd":"%s"}\n' "$WT" > "$rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$WT','$rollout',$((now - 3600)),1,$now);"
out="$(run_wj --apply 2>&1)"
check "a freshly archived Codex task keeps an otherwise old worktree" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$tid"*) ok "the inventory exposes the archived-session lease" ;; *) bad "the inventory exposes the archived-session lease" ;; esac
claims="$(run_wj --claims "$tid" 2>&1)"
case "$claims" in *'RECENT'*'Codex'*"$tid"*'archived'*'remaining='*) ok "--claims exposes archived status and remaining grace" ;; *) bad "--claims exposes archived status and remaining grace" ;; esac
check "--claims can filter one task without inventory noise" test "$(printf '%s\n' "$claims" | wc -l | tr -d ' ')" -eq 2

new_fixture codex-archived-tool-workdir
age_worktree 72
tid=34444444-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/archived-tool-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$PRIMARY','$rollout',$((now - 60)),1,$now);"
out="$(run_wj --apply 2>&1)"
check "a recent archived Codex tool workdir keeps an old worktree" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$tid"*'structured-tool-call'*) ok "the inventory exposes the derived Codex lease" ;; *) bad "the inventory exposes the derived Codex lease" ;; esac
claims="$(run_wj --claims "$WT" 2>&1)"
wt_claim_path="$(cd -P "$WT" && pwd)"
case "$claims" in
  *'RECENT_TOOL'*'Codex'*"$tid"*"path=$wt_claim_path"*) ok "--claims by path exposes the derived Codex lease" ;;
  *) bad "--claims by path exposes the derived Codex lease"; printf '# claims output: %s\n' "$claims" ;;
esac

new_fixture codex-archived-missing-cwd-tool-workdir
age_worktree 72
tid=34445444-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/archived-missing-cwd-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$rollout"
missing_cwd="$CASE/deleted-codex-cwd"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$missing_cwd','$rollout',$((now - 60)),1,$now);"
out="$(run_wj --apply 2>&1)"
check "a recent archived Codex rollout survives a missing recorded cwd" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$tid"*'structured-tool-call'*) ok "the missing-cwd Codex lease remains observable" ;; *) bad "the missing-cwd Codex lease remains observable" ;; esac

new_fixture codex-large-tail-record
age_worktree 72
tid=34454545-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/large-tail-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$rollout"
printf '{"type":"event_msg","payload":{"message":"' >> "$rollout"
head -c 2097152 /dev/zero | tr '\0' x >> "$rollout"
printf '"}}\n' >> "$rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$PRIMARY','$rollout',$now,1,$now);"
run_wj --apply >/dev/null 2>&1
check "a multi-megabyte tail record does not hide a recent Codex tool claim" test -d "$WT"

new_fixture codex-unrelated-malformed-recent
age_worktree 72
tid=34545454-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/unrelated-malformed-rollout.jsonl"
printf '{not-json\n' > "$rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$PRIMARY','$rollout',$now,1,$now);"
run_wj --apply >/dev/null 2>&1
check "an unrelated malformed recent transcript does not blind an old worktree" test ! -d "$WT"

new_fixture codex-matching-malformed-recent
age_worktree 72
tid=34646464-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/matching-malformed-rollout.jsonl"
printf '{"path":"%s"\n' "$WT" > "$rollout"
now="$(date +%s)"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$PRIMARY','$rollout',$now,1,$now);"
rc=0; run_wj --apply >/dev/null 2>&1 || rc=$?
check "a malformed recent transcript naming the target fails closed" test -d "$WT"
check "a malformed matching transcript fails the run" test "$rc" -ne 0

new_fixture codex-archive-expired
age_worktree 72
tid=35353535-4444-7555-8666-777777777777
make_codex_state
rollout="$CASE/expired-rollout.jsonl"; printf '{"cwd":"%s"}\n' "$WT" > "$rollout"
old=$(( $(date +%s) - 73 * 3600 ))
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path,updated_at,archived,archived_at) values ('$tid','$WT','$rollout',$old,1,$old);"
run_wj --apply >/dev/null 2>&1
check "an expired Codex archive lease does not pin the worktree" test ! -d "$WT"

new_fixture claude-recent-inactive
age_worktree 72
sid=36363636-4444-4555-8666-777777777777
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$sid" "$WT" > "$transcript"
out="$(run_wj --apply 2>&1)"
check "recent inactive Claude transcript activity keeps an old worktree" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$sid"*) ok "the inventory exposes the Claude session lease" ;; *) bad "the inventory exposes the Claude session lease" ;; esac

# Under disk pressure the lease is CC_WJ_PRESSURE_SESSION_GRACE_HOURS (default 2): the
# same lease, five hours old, no longer pins the worktree.
new_fixture claude-recent-inactive-pressure
age_worktree 72
sid=36363636-4444-4555-8666-888888888888
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$sid" "$WT" > "$transcript"
touch -t "$(date -v-5H '+%Y%m%d%H%M.%S' 2>/dev/null || date -d '5 hours ago' '+%Y%m%d%H%M.%S')" "$transcript"
run_wj --apply >/dev/null 2>&1
check "a five-hour-old lease keeps the worktree without disk pressure" test -d "$WT"
CC_WJ_PRESSURE_FREE_GB=99999 run_wj --apply >/dev/null 2>&1
check "and under disk pressure it does not" test ! -d "$WT"

new_fixture claude-recent-tool-workdir
age_worktree 72
sid=36464646-4444-4555-8666-777777777777
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '%s\n' \
  "{\"type\":\"user\",\"sessionId\":\"$sid\",\"cwd\":\"$PRIMARY\",\"message\":{\"content\":\"finish task\"}}" \
  "{\"type\":\"assistant\",\"sessionId\":\"$sid\",\"cwd\":\"$PRIMARY\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"input\":{\"workdir\":\"$WT\"}}]}}" > "$transcript"
out="$(run_wj --apply 2>&1)"
check "recent inactive Claude tool workdir keeps an old worktree" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$sid"*'structured-tool-call'*) ok "the inventory exposes the derived Claude lease" ;; *) bad "the inventory exposes the derived Claude lease" ;; esac

new_fixture claude-recent-missing-cwd-tool-workdir
age_worktree 72
sid=36465646-4444-4555-8666-777777777777
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
missing_cwd="$CASE/deleted-claude-cwd"
printf '%s\n' \
  "{\"type\":\"user\",\"sessionId\":\"$sid\",\"cwd\":\"$missing_cwd\",\"message\":{\"content\":\"finish task\"}}" \
  "{\"type\":\"assistant\",\"sessionId\":\"$sid\",\"cwd\":\"$missing_cwd\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"input\":{\"workdir\":\"$WT\"}}]}}" > "$transcript"
out="$(run_wj --apply 2>&1)"
check "a recent Claude transcript survives a missing recorded cwd" test -d "$WT"
case "$out" in *'KEEP(recent-session)'*"$sid"*'structured-tool-call'*) ok "the missing-cwd Claude lease remains observable" ;; *) bad "the missing-cwd Claude lease remains observable" ;; esac

new_fixture claude-recent-expired
age_worktree 72
sid=37373737-4444-4555-8666-777777777777
mkdir -p "$CLAUDE_PROJECTS/project"
transcript="$CLAUDE_PROJECTS/project/$sid.jsonl"
printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$sid" "$WT" > "$transcript"
stamp="$(date -v-73H '+%Y%m%d%H%M.%S' 2>/dev/null || date -d '73 hours ago' '+%Y%m%d%H%M.%S')"
touch -t "$stamp" "$transcript"
run_wj --apply >/dev/null 2>&1
check "an expired Claude transcript lease does not pin the worktree" test ! -d "$WT"

new_fixture claims-read-only
age_worktree 72
run_wj --claims --apply >/dev/null 2>&1
check "--claims stays read-only even when combined with --apply" test -d "$WT"

new_fixture malformed-session-grace
age_worktree 72
rc=0
CC_WJ_SESSION_GRACE_HOURS=tomorrow run_wj --apply >/dev/null 2>&1 || rc=$?
check "a malformed session grace refuses the run" test "$rc" -ne 0
check "a malformed session grace removes nothing" test -d "$WT"

new_fixture codex-tool-workdir
age_worktree 72
tid=44444444-5555-7666-8777-888888888888
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/rollout.jsonl"
printf '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir=%s"}}\n' "$WT" > "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$PRIMARY','$rollout');"
out="$(run_wj --apply 2>&1)"
check "an active Codex structured tool workdir keeps its worktree" test -d "$WT"
case "$out" in *'tool call'*) ok "the structured-tool keep reason is visible" ;; *) bad "the structured-tool keep reason is visible" ;; esac

new_fixture codex-self-tool-workdir
age_worktree 72
tid=44555555-5555-7666-8777-888888888888
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/rollout.jsonl"
printf '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir=%s"}}\n' "$WT" > "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$PRIMARY','$rollout');"
CODEX_THREAD_ID="$tid" run_wj --apply >/dev/null 2>&1
check "the cleanup task's own tool mention does not pin another worktree" test ! -d "$WT"

new_fixture codex-historical-tool-workdir
age_worktree 72
tid=45454545-5555-7666-8777-888888888888
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/rollout.jsonl"
printf '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir=%s"}}\n' "$WT" > "$rollout"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"next task"}}' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"another task"}}' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"current task"}}' >> "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$PRIMARY','$rollout');"
run_wj --apply >/dev/null 2>&1
check "a historical Codex tool call outside the current two user turns does not pin a worktree" test ! -d "$WT"

new_fixture codex-archive-during-scan
age_worktree 72
tid=46464646-5555-7666-8777-888888888888
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
old_rollout="$CASE/moving-rollout.jsonl"
new_rollout="$CASE/archived-rollout.jsonl"
printf '{"path":"%s"\n' "$WT" > "$old_rollout"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$new_rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$PRIMARY','$old_rollout');"
OTHER="$CASE/unrelated-worktree"
git -C "$PRIMARY" worktree add -q -b unrelated "$OTHER" origin/main
age_worktree 72 "$OTHER"
archive_hook="$CASE/archive-task.sh"
cat > "$archive_hook" <<HOOK
#!/usr/bin/env bash
sqlite3 "$CODEX_STATE" "update threads set rollout_path='$new_rollout', updated_at=strftime('%s','now'), archived=1, archived_at=strftime('%s','now') where id='$tid';"
HOOK
chmod +x "$archive_hook"
rc=0; out="$(LSOF_EXACT_CLOSED=1 LSOF_EXACT_CLOSED_HOOK="$archive_hook" run_wj --apply 2>&1)" || rc=$?
check "a Codex archive race keeps the worktree named by the archived rollout" test -d "$WT"
check "a Codex archive race does not claim an unrelated worktree" test ! -d "$OTHER"
check "a released writer lock does not poison the whole run" test "$rc" -eq 0
case "$out" in *'KEEP(recent-session)'*"$tid"*) ok "the archive-race lease is visible as recent-session evidence" ;; *) bad "the archive-race lease is visible as recent-session evidence"; printf '# output: %s\n' "$out" ;; esac

new_fixture transcript-snapshot-cache
cache_transcript="$CASE/cache-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"older"}}' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"current"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$cache_transcript"
printf '{"type":"event_msg","payload":{"message":"' >> "$cache_transcript"
head -c 2097152 /dev/zero | tr '\0' x >> "$cache_transcript"
printf '"}}\n' >> "$cache_transcript"
cache_dir="$CASE/transcript-cache"; cache_trace="$CASE/cache-trace"; query_trace="$CASE/query-trace"
cache_other="$CASE/not-this-worktree"; mkdir -p "$cache_other"
cache_result="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$cache_dir" CC_WJ_TRANSCRIPT_CACHE_TRACE="$cache_trace" \
  CC_WJ_TRANSCRIPT_QUERY_TRACE="$query_trace" \
  bash -c 'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?; _cc_wj_transcript_claims_path Codex "$2" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$cache_transcript" "$WT" "$cache_other")"
check "the cached transcript snapshot preserves matching and non-matching results" test "$cache_result" = "0 1"
cache_builds="$(wc -l < "$cache_trace" | tr -d ' ')"
check "one activity snapshot indexes a large transcript once across candidate paths" test "$cache_builds" -eq 1
query_processes="$(wc -l < "$query_trace" | tr -d ' ')"
check "one activity snapshot starts Python once across candidate paths" test "$query_processes" -eq 1

malformed_cache_transcript="$CASE/malformed-cache-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"current"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}" > "$malformed_cache_transcript"
malformed_cache_dir="$CASE/malformed-transcript-cache"
malformed_query_trace="$CASE/malformed-query-trace"
malformed_cache_result="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$malformed_cache_dir" \
  CC_WJ_TRANSCRIPT_QUERY_TRACE="$malformed_query_trace" \
  bash -c 'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?; _cc_wj_transcript_claims_path Codex "$2" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$malformed_cache_transcript" "$WT" "$cache_other")"
check "a malformed canonical tool record stays fail closed for every candidate" test "$malformed_cache_result" = "2 2"
malformed_query_processes="$(wc -l < "$malformed_query_trace" | tr -d ' ')"
# Two candidates, and each reads a record that stays malformed twice: once, then once more
# after the torn-record wait. None of the four goes through the shared fast path.
check "malformed relevant evidence bypasses the shared fast path" test "$malformed_query_processes" -eq 4

escaped_target="$CASE/測試-worktree"
escaped_transcript="$CASE/escaped-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$CASE/\\u6e2c\\u8a66-worktree\"}}" > "$escaped_transcript"
escaped_cache_dir="$CASE/escaped-transcript-cache"
escaped_query_trace="$CASE/escaped-query-trace"
escaped_result="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_CACHE_DIR="$escaped_cache_dir" \
  CC_WJ_TRANSCRIPT_QUERY_TRACE="$escaped_query_trace" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?; _cc_wj_transcript_claims_path Codex "$2" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$escaped_transcript" "$cache_other" "$escaped_target")"
check "JSON-escaped Unicode tool paths survive the shared fast path" test "$escaped_result" = "1 0"
escaped_query_processes="$(wc -l < "$escaped_query_trace" | tr -d ' ')"
check "the normalized Unicode claim reuses one interpreter" test "$escaped_query_processes" -eq 1

byte_target="$CASE/"$'\377'"-worktree"
byte_transcript="$CASE/non-utf8-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir='"$CASE"'/\udcff-worktree"}}' > "$byte_transcript"
byte_cache_dir="$CASE/non-utf8-transcript-cache"
byte_result="$(LC_ALL=C CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_CACHE_DIR="$byte_cache_dir" \
  bash -c 'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?; _cc_wj_transcript_claims_path Codex "$2" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$byte_transcript" "$cache_other" "$byte_target")"
check "a surrogate-escaped filesystem byte survives the shared fast path" test "$byte_result" = "1 0"

lone_surrogate_transcript="$CASE/lone-surrogate-rollout.jsonl"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir='"$WT"' \ud800"}}' > "$lone_surrogate_transcript"
lone_surrogate_cache="$CASE/lone-surrogate-cache"
lone_surrogate_trace="$CASE/lone-surrogate-trace"
lone_surrogate_result="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_CACHE_DIR="$lone_surrogate_cache" \
  CC_WJ_TRANSCRIPT_QUERY_TRACE="$lone_surrogate_trace" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?; _cc_wj_transcript_claims_path Codex "$2" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$lone_surrogate_transcript" "$WT" "$cache_other")"
check "an unsupported lone surrogate retains exact claim answers" test "$lone_surrogate_result" = "0 1"
lone_surrogate_queries="$(wc -l < "$lone_surrogate_trace" | tr -d ' ')"
check "an unsupported lone surrogate bypasses the projection fast path" test "$lone_surrogate_queries" -eq 2

collision_first=/tmp/cc-reaper-collision-2pnsrgg4jq7d
collision_second=/tmp/cc-reaper-collision-3ecjmulj4j9o
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' \
  '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir=/unrelated"}}' > "$collision_first"
printf '%s\n' \
  '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish task"}}' > "$collision_second"
printf '{"type":"response_item","payload":{"type":"custom_tool_call","input":"workdir=%s"}}\n' \
  "$WT" >> "$collision_second"
collision_cache="$CASE/collision-cache"
collision_result="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_CACHE_DIR="$collision_cache" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$4"; a=$?; _cc_wj_transcript_claims_path Codex "$3" "$4"; b=$?; printf "%s %s\n" "$a" "$b"' \
  _ "$WJ" "$collision_first" "$collision_second" "$WT")"
check "a cksum collision cannot reuse another transcript's projection" test "$collision_result" = "1 0"
rm -f "$collision_first" "$collision_second"

grep_failure_bin="$CASE/grep-failure-bin"
mkdir -p "$grep_failure_bin"
printf '#!/bin/sh\nexit 2\n' > "$grep_failure_bin/grep"
chmod +x "$grep_failure_bin/grep"
grep_failure_cache="$CASE/grep-failure-cache"
grep_failure_result="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_CACHE_DIR="$grep_failure_cache" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3" >/dev/null; PATH="$4:$PATH"; _cc_wj_transcript_claims_path Codex "$2" "$3"; printf "%s\n" "$?"' \
  _ "$WJ" "$escaped_transcript" "$escaped_target" "$grep_failure_bin")"
check "a projection grep error fails closed" test "$grep_failure_result" = "2"

mixed_target="$CASE/café-worktree"
mixed_transcript="$CASE/mixed-escaped-rollout.jsonl"
python3 - "$mixed_transcript" "$CASE" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
user = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "finish task"}}
tool = {"type": "response_item", "payload": {"type": "custom_tool_call", "input": f"workdir={sys.argv[2]}/café-worktree"}}
encoded_tool = json.dumps(tool).replace("/", r"\/").replace(r"\u00e9", r"\u00E9")
path.write_text(json.dumps(user) + "\n" + encoded_tool + "\n")
PY
mixed_result="$(CC_WJ_CONFIG="$CASE/no-config" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; printf "%s\n" "$?"' \
  _ "$WJ" "$mixed_transcript" "$mixed_target")"
check "mixed solidus and uppercase Unicode escapes retain a tool claim" test "$mixed_result" = 0

# A live session appends its transcript a line at a time. A read that lands mid-line sees a
# torn last record; the janitor reads once more after the writer finishes it (2026-10-01).
torn_target="$CASE/torn-worktree"
torn_transcript="$CASE/torn-rollout.jsonl"
torn_rest="$CASE/torn-rest"
python3 - "$torn_transcript" "$torn_rest" "$torn_target" <<'PY'
import json, sys
path, rest, target = sys.argv[1:]
user = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "go"}}
tool = json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "input": f"workdir={target}"}})
cut = len(tool) // 2
open(path, "w").write(json.dumps(user) + "\n" + tool[:cut])
open(rest, "w").write(tool[cut:] + "\n")
PY
cp "$torn_transcript" "$CASE/torn-forever.jsonl"
( sleep 0.3; cat "$torn_rest" >> "$torn_transcript" ) &
torn_result="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_RETRY_SECONDS=1 bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; printf "%s\n" "$?"' \
  _ "$WJ" "$torn_transcript" "$torn_target")"
wait
check "a torn last record the writer then completes is read again and its claim found" test "$torn_result" = 0
torn_forever="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_RETRY_SECONDS=0 bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; printf "%s\n" "$?"' \
  _ "$WJ" "$CASE/torn-forever.jsonl" "$torn_target")"
check "a record still torn on the second read stays unparsable and fails closed" test "$torn_forever" = 2
torn_twice="$(CC_WJ_CONFIG="$CASE/no-config" CC_WJ_TRANSCRIPT_RETRY_SECONDS=2 bash -c \
  'source "$1"; start=$SECONDS
   _cc_wj_transcript_claims_path Codex "$2" "$3"; a=$?
   _cc_wj_transcript_claims_path Codex "$2" "$3"; b=$?
   printf "%s %s %s\n" "$a" "$b" "$((SECONDS - start < 4))"' \
  _ "$WJ" "$CASE/torn-forever.jsonl" "$torn_target")"
check "a transcript that stays torn waits once per process, not once per candidate" test "$torn_twice" = "2 2 1"


nested_target="$CASE/café-nested-worktree"
nested_transcript="$CASE/nested-escaped-rollout.jsonl"
python3 - "$nested_transcript" "$nested_target" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
user = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "finish task"}}
nested = json.dumps({"workdir": sys.argv[2]}).replace("/", r"\/").replace(r"\u00e9", r"\u00E9")
tool = {"type": "response_item", "payload": {"type": "custom_tool_call", "input": nested}}
path.write_text(json.dumps(user) + "\n" + json.dumps(tool) + "\n")
PY
nested_result="$(CC_WJ_CONFIG="$CASE/no-config" bash -c \
  'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"; printf "%s\n" "$?"' \
  _ "$WJ" "$nested_transcript" "$nested_target")"
check "nested JSON Codex arguments retain an escaped tool path claim" test "$nested_result" = 0

persistent_dir="$CASE/persistent-transcript-index"; persistent_trace="$CASE/persistent-trace"
for generation in one two; do
  CC_WJ_TRANSCRIPT_CACHE_DIR="$CASE/cache-$generation" \
    CC_WJ_TRANSCRIPT_INDEX_DIR="$persistent_dir" \
    CC_WJ_TRANSCRIPT_CACHE_TRACE="$persistent_trace" \
    bash -c 'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"' \
    _ "$WJ" "$cache_transcript" "$WT" >/dev/null
done
persistent_builds="$(wc -l < "$persistent_trace" | tr -d ' ')"
check "an unchanged transcript reuses its persistent offset index across snapshots" test "$persistent_builds" -eq 1
if grep -R -F -q -- "$WT" "$persistent_dir"; then
  bad "the persistent transcript index contains no normalized tool input"
else
  ok "the persistent transcript index contains no normalized tool input"
fi
printf '%s\n' '{"type":"event_msg","payload":{"message":"changed"}}' >> "$cache_transcript"
CC_WJ_TRANSCRIPT_CACHE_DIR="$CASE/cache-three" \
  CC_WJ_TRANSCRIPT_INDEX_DIR="$persistent_dir" \
  CC_WJ_TRANSCRIPT_CACHE_TRACE="$persistent_trace" \
  bash -c 'source "$1"; _cc_wj_transcript_claims_path Codex "$2" "$3"' \
  _ "$WJ" "$cache_transcript" "$WT" >/dev/null
persistent_builds="$(wc -l < "$persistent_trace" | tr -d ' ')"
check "a changed transcript rebuilds the persistent evidence" test "$persistent_builds" -eq 2

new_fixture codex-unmappable
age_worktree 72
tid=55555555-6666-7777-8888-999999999999
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rc=0; out="$(run_wj --apply 2>&1)" || rc=$?
check "an unmappable live Codex claim removes nothing" test -d "$WT"
check "an unmappable live Codex claim fails the run" test "$rc" -ne 0
case "$out" in *'could not be mapped'*) ok "the failed mapping is named" ;; *) bad "the failed mapping is named" ;; esac

new_fixture codex-race
age_worktree 72
tid=66666666-7777-7888-8999-aaaaaaaaaaaa
lock="$CODEX_LOCKS/$tid.lock"; : > "$lock"
printf 'p9\nn%s\n' "$lock" > "$LSOF_LOCK_FILE"
make_codex_state
rollout="$CASE/rollout.jsonl"; : > "$rollout"
sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$WT','$rollout');"
export LSOF_LOCK_AFTER=2
out="$(run_wj --apply 2>&1)"
unset LSOF_LOCK_AFTER
check "a Codex claim appearing before removal wins the race" test -d "$WT"
case "$out" in *'appeared before removal'*) ok "the race keep reason is visible" ;; *) bad "the race keep reason is visible" ;; esac

new_fixture scheduled-report
age_worktree 72
run_wj --scheduled >/dev/null 2>&1
check "scheduled mode reports without its cc-reaper opt-in" test -d "$WT"

new_fixture scheduled-apply
age_worktree 72
CC_WJ_SCHEDULE_APPLY=1 run_wj --scheduled >/dev/null 2>&1
check "scheduled mode applies when the cc-reaper policy opts in" test ! -d "$WT"

new_fixture interrupted-temp-cleanup
interrupt_tmp="$CASE/tmp"; interrupt_marker="$CASE/lsof-started"; interrupt_traps="$CASE/caller-traps"
mkdir -p "$interrupt_tmp"
env PATH="$BIN:$PATH" TMPDIR="$interrupt_tmp" LSOF_SLEEP_MARKER="$interrupt_marker" \
  LSOF_SLEEP_SECONDS=2 CC_WJ_CONFIG="$CASE/no-config" CC_WJ_LOG="$CASE/wj.log" \
  CC_WJ_STATE_DIR="$CASE/state" CC_WJ_CLAUDE_SESSIONS="$CLAUDE_SESSIONS" \
  CC_WJ_CLAUDE_PROJECTS="$CLAUDE_PROJECTS" CC_WJ_CODEX_LOCKS="$CODEX_LOCKS" \
  CC_WJ_CODEX_STATE_DB="$CODEX_STATE" CC_WJ_NOTIFY_MIN_GB=999999 \
  INTERRUPT_TRAP_MARKER="$interrupt_traps" bash -c \
  'trap '\''printf "EXIT\\n" >> "$INTERRUPT_TRAP_MARKER"'\'' EXIT; trap '\''printf "TERM\\n" >> "$INTERRUPT_TRAP_MARKER"; exit 143'\'' TERM; source "$1"; _cc_wj_run --repo "$2"' \
  _ "$WJ" "$PRIMARY" >/dev/null 2>&1 &
interrupt_pid=$!
for _ in 1 2 3 4 5; do
  [ -e "$interrupt_marker" ] && break
  sleep 1
done
kill -TERM "$interrupt_pid" 2>/dev/null || true
wait "$interrupt_pid" 2>/dev/null || true
interrupt_dirs="$(find "$interrupt_tmp" -maxdepth 1 -type d -name 'cc-wj.*' | wc -l | tr -d ' ')"
check "an interrupted run removes its private transcript projection directory" test "$interrupt_dirs" -eq 0
check "an interrupted sourced run restores the caller TERM trap" grep -q '^TERM$' "$interrupt_traps"
check "an interrupted sourced run restores the caller EXIT trap" grep -q '^EXIT$' "$interrupt_traps"

scavenge_tmp="$CASE/scavenge-tmp"
mkdir -p "$scavenge_tmp/cc-wj.OLDONE" "$scavenge_tmp/cc-wj.NEWONE" \
  "$scavenge_tmp/cc-wj.DEAD01" "$scavenge_tmp/cc-wj.LIVE01"
touch -t 202001010000 "$scavenge_tmp/cc-wj.OLDONE" "$scavenge_tmp/cc-wj.DEAD01" \
  "$scavenge_tmp/cc-wj.LIVE01"
printf '%s\n' 999999 > "$scavenge_tmp/cc-wj.DEAD01/.owner-pid"
printf '%s\n' "$$" > "$scavenge_tmp/cc-wj.LIVE01/.owner-pid"
TMPDIR="$scavenge_tmp" bash -c 'source "$1"; _cc_wj_scavenge_private_temp' _ "$WJ"
check "the next run removes an old unowned private directory" test ! -d "$scavenge_tmp/cc-wj.OLDONE"
check "the next run removes a private directory whose owner died" test ! -d "$scavenge_tmp/cc-wj.DEAD01"
check "the scavenger preserves a new directory before its owner marker is written" test -d "$scavenge_tmp/cc-wj.NEWONE"
check "the scavenger preserves a private directory whose owner is alive" test -d "$scavenge_tmp/cc-wj.LIVE01"

if command -v zsh >/dev/null 2>&1; then
  empty_scavenge_tmp="$CASE/empty-scavenge-tmp"
  mkdir -p "$empty_scavenge_tmp"
  TMPDIR="$empty_scavenge_tmp" zsh -c 'source "$1"; _cc_wj_scavenge_private_temp' _ "$WJ"
  check "zsh accepts an empty private-temp root" test $? -eq 0
else
  ok "zsh not installed, empty private-temp root case skipped"
fi

captured_pid_file="$CASE/captured-run-pid"
captured_pid_result="$(bash -c \
  'source "$1"; ( _cc_wj_capture_run_pid; printf "%s\n" "$_CC_WJ_RUN_PID" > "$2" ) & child=$!; wait "$child"; printf "%s %s\n" "$child" "$(cat "$2")"' \
  _ "$WJ" "$captured_pid_file")"
captured_pid_actual="${captured_pid_result%% *}"
captured_pid_recorded="${captured_pid_result#* }"
check "a sourced background run records its executing pid, not the parent shell" \
  test "$captured_pid_actual" = "$captured_pid_recorded"

early_scavenge_tmp="$CASE/early-scavenge-tmp"
mkdir -p "$early_scavenge_tmp/cc-wj.EARLY1"
printf '%s\n' 999999 > "$early_scavenge_tmp/cc-wj.EARLY1/.owner-pid"
TMPDIR="$early_scavenge_tmp" CC_WJ_CONFIG="$CASE/no-config" bash "$WJ" --help >/dev/null
check "private-temp scavenging runs before a help-mode early return" test ! -d "$early_scavenge_tmp/cc-wj.EARLY1"

new_fixture harness-discovery
age_worktree 72
out="$(PATH="$BIN:$PATH" CC_WJ_CONFIG="$CASE/no-config" CC_WJ_ROOT="$CASE/no-source-root" \
  CC_WJ_HARNESS_ROOTS="$CASE" CC_WJ_CLAUDE_SESSIONS="$CASE/no-claude" \
  CC_WJ_CODEX_LOCKS="$CASE/no-codex" CC_WJ_LOG="$CASE/wj.log" \
  CC_WJ_STATE_DIR="$CASE/state" bash "$WJ" 2>&1)"
WT_PHYS="$(cd -P "$WT" && pwd)"
case "$out" in
  *"WORKTREE  $WT_PHYS"*) ok "a harness-owned repository outside source roots is discovered" ;;
  *) bad "a harness-owned repository outside source roots is discovered"; printf '%s\n' "$out" ;;
esac
count="$(printf '%s\n' "$out" | grep -cF "WORKTREE  $WT_PHYS")"
check "harness discovery deduplicates linked worktrees by git common directory" test "$count" -eq 1

# An accepted task's annotation (`claude-task-done`, beside the `claude-task-worktree`
# marker) waives its worktree's recent-session lease, never a live claim. A Codex task that
# archives while its claim is read answers "lease" before the live tasks listed after it
# have been read. Prints the report for a fresh worktree carrying the annotation.
done_archive_race() { # <fixture> <yes: a live Codex task listed after it names the worktree>
  local tid=47474747-5555-7666-8777-888888888888 live=48484848-5555-7666-8777-888888888888
  local old_rollout new_rollout hook
  new_fixture "$1"
  make_codex_state
  old_rollout="$CASE/moving-rollout.jsonl"
  new_rollout="$CASE/archived-rollout.jsonl"
  printf '{"path":"%s"\n' "$WT" > "$old_rollout"
  printf '%s\n' \
    '{"type":"response_item","payload":{"type":"message","role":"user","content":"finish"}}' \
    "{\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"input\":\"workdir=$WT\"}}" > "$new_rollout"
  : > "$CODEX_LOCKS/$tid.lock"
  printf 'p9\nn%s\n' "$CODEX_LOCKS/$tid.lock" > "$LSOF_LOCK_FILE"
  sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$tid','$PRIMARY','$old_rollout');"
  if [ "$2" = yes ]; then
    cp "$new_rollout" "$CASE/live-rollout.jsonl"
    : > "$CODEX_LOCKS/$live.lock"
    printf 'p10\nn%s\n' "$CODEX_LOCKS/$live.lock" >> "$LSOF_LOCK_FILE"
    sqlite3 "$CODEX_STATE" "insert into threads(id,cwd,rollout_path) values ('$live','$PRIMARY','$CASE/live-rollout.jsonl');"
  fi
  hook="$CASE/archive-task.sh"
  cat > "$hook" <<HOOK
#!/usr/bin/env bash
sqlite3 "$CODEX_STATE" "update threads set rollout_path='$new_rollout', updated_at=strftime('%s','now'), archived=1, archived_at=strftime('%s','now') where id='$tid';"
HOOK
  chmod +x "$hook"
  printf 'head=%s\n' "$(git -C "$WT" rev-parse HEAD)" > "$(git -C "$WT" rev-parse --absolute-git-dir)/claude-task-done"
  LSOF_EXACT_CLOSED=1 LSOF_EXACT_CLOSED_HOOK="$hook" run_wj 2>&1
}
out="$(done_archive_race done-archive-race no)"
case "$out" in
  *'classification: REMOVABLE'*'done: claude-task-done at HEAD'*) ok "an accepted task is not kept by the lease an archive race turns its claim into" ;;
  *) bad "an accepted task is not kept by the lease an archive race turns its claim into"; printf '# output: %s\n' "$out" ;;
esac
out="$(done_archive_race done-archive-race-live yes)"
case "$out" in
  *'classification: KEEP(active-session)'*'active Codex session 48484848-5555-7666-8777-888888888888'*) ok "and is still kept by a live claim read after that lease" ;;
  *) bad "and is still kept by a live claim read after that lease"; printf '# output: %s\n' "$out" ;;
esac

# An unreadable transcript names the open error, so a denied file and a vanished one differ.
new_fixture unreadable-transcript-reason
mkdir -p "$CLAUDE_PROJECTS/denied"
denied="$CLAUDE_PROJECTS/denied/49494949-5555-4666-8777-888888888888.jsonl"
printf '{"cwd":"/nowhere"}\n' > "$denied"; chmod 000 "$denied"
out="$(run_wj 2>&1)"
chmod 600 "$denied"
case "$out" in
  *'is unreadable (Permission denied)'*) ok "an unreadable recent transcript reports why it could not be opened" ;;
  *) bad "an unreadable recent transcript reports why it could not be opened"; printf '# output: %s\n' "$out" ;;
esac
reason="$(bash -c 'source "$1"; _cc_wj_open_error "$2/missing"; _cc_wj_open_error "$3"' _ "$WJ" "$CASE" "$denied")"
check "a missing file reports ENOENT and an openable one reports unknown" \
  test "$reason" = "No such file or directory
unknown"

# A session entering a worktree moves its transcript after the listing; the scan lists again.
new_fixture transcript-moved
age_worktree 72
sid=50505050-5555-4666-8777-888888888888
mkdir -p "$CLAUDE_PROJECTS/primary" "$CLAUDE_PROJECTS/entered" "$CASE/move-bin"
printf '{"cwd":"%s"}\n' "$WT" > "$CLAUDE_PROJECTS/primary/$sid.jsonl"
cat > "$CASE/move-bin/find" <<STUB
#!/usr/bin/env bash
/usr/bin/find "\$@"
case " \$* " in *" -mmin "*) [ -e "$CASE/moved" ] || { mv "$CLAUDE_PROJECTS/primary/$sid.jsonl" "$CLAUDE_PROJECTS/entered/"; : > "$CASE/moved"; } ;; esac
STUB
chmod +x "$CASE/move-bin/find"
out="$(PATH="$CASE/move-bin:$PATH" run_wj 2>&1)"
check "the transcript was moved after the first listing" test -e "$CASE/moved"
case "$out" in
  *'unreadable'*) bad "a transcript moved mid-scan is read at its new path"; printf '# output: %s\n' "$out" ;;
  *"recent Claude session $sid"*) ok "a transcript moved mid-scan is read at its new path" ;;
  *) bad "a transcript moved mid-scan is read at its new path"; printf '# output: %s\n' "$out" ;;
esac

# A named session writes a title record before any message; that transcript claims nothing.
new_fixture title-only-transcript
age_worktree 72
mkdir -p "$CLAUDE_PROJECTS/primary"
printf '{"type":"custom-title","customTitle":"dashboard","sessionId":"51515151-5555-4666-8777-888888888888"}\n' \
  > "$CLAUDE_PROJECTS/primary/51515151-5555-4666-8777-888888888888.jsonl"
out="$(run_wj --apply 2>&1)"
check "a title-only transcript does not stop a sweep" test ! -d "$WT"
new_fixture title-only-unread
age_worktree 72
mkdir -p "$CLAUDE_PROJECTS/primary" "$CASE/grep-bin"
printf '{"type":"custom-title","customTitle":"dashboard","sessionId":"53535353-5555-4666-8777-888888888888"}\n' \
  > "$CLAUDE_PROJECTS/primary/53535353-5555-4666-8777-888888888888.jsonl"
cat > "$CASE/grep-bin/grep" <<'STUB'
#!/usr/bin/env bash
case "$*" in *'"message"'*) exit 2 ;; esac
exec /usr/bin/grep "$@"
STUB
chmod +x "$CASE/grep-bin/grep"
PATH="$CASE/grep-bin:$PATH" run_wj --apply >/dev/null 2>&1
check "a title-only transcript grep cannot read still fails closed" test -d "$WT"
new_fixture message-without-cwd
age_worktree 72
mkdir -p "$CLAUDE_PROJECTS/primary"
printf '{"type":"user","message":{"role":"user","content":"go"}}\n' \
  > "$CLAUDE_PROJECTS/primary/52525252-5555-4666-8777-888888888888.jsonl"
out="$(run_wj --apply 2>&1)"
check "a transcript with a message but no cwd still fails closed" test -d "$WT"
case "$out" in
  *'has no mappable cwd'*) ok "and names the missing cwd" ;;
  *) bad "and names the missing cwd"; printf '# output: %s\n' "$out" ;;
esac

if [ "$failures" -gt 0 ]; then
  printf '%d test failure(s)\n' "$failures"
  exit 1
fi
printf 'worktree-active-sessions: all tests passed\n'
