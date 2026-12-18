#!/usr/bin/env bash
# Tests for shell/worktree-janitor.sh
# TAP-style: prints "ok - ..." / "not ok - ...", exits non-zero on any failure.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py  # the real runner reaps real VMs (stima-api#8631)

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

# Check whether a file contains a fixed/regex pattern (safe from SIGPIPE)
file_has() {
  local file="$1" pattern="$2"
  grep -q -- "$pattern" "$file" 2>/dev/null
}

# Check lines after a matched pattern in a file
file_after() {
  local file="$1" before="$2" count="$3" pattern="$4"
  local section
  section=$(grep -A "$count" -- "$before" "$file" 2>/dev/null) || return 1
  echo "$section" | grep -q -- "$pattern" 2>/dev/null
}

# ─── Fixture setup ────────────────────────────────────────────────────────────

TMPDIR_ROOT=$(mktemp -d)
[ -n "${WJ_KEEP_TMP:-}" ] || trap 'rm -rf "$TMPDIR_ROOT"' EXIT

ORIGIN="$TMPDIR_ROOT/origin.git"
PRIMARY="$TMPDIR_ROOT/primary"
WT_DIRTY="$TMPDIR_ROOT/wt-dirty"
WT_CLEAN="$TMPDIR_ROOT/wt-clean"
WT_RESIDUE="$TMPDIR_ROOT/wt-residue"

# Create bare origin
git init --bare "$ORIGIN" -b main >/dev/null 2>&1

# Primary clone with initial commit
git clone "$ORIGIN" "$PRIMARY" >/dev/null 2>&1
git -C "$PRIMARY" config user.email "test@test.com"
git -C "$PRIMARY" config user.name "Test"
echo "init" > "$PRIMARY/README.md"
git -C "$PRIMARY" add README.md
git -C "$PRIMARY" commit -m "init" >/dev/null 2>&1
git -C "$PRIMARY" push origin main >/dev/null 2>&1

# Dirty worktree: has an uncommitted file
git -C "$PRIMARY" branch wt-dirty-branch >/dev/null 2>&1
git -C "$PRIMARY" worktree add "$WT_DIRTY" wt-dirty-branch >/dev/null 2>&1
git -C "$WT_DIRTY" config user.email "test@test.com"
git -C "$WT_DIRTY" config user.name "Test"
echo "dirty" > "$WT_DIRTY/dirty.txt"

# Clean worktree: no dirty files
git -C "$PRIMARY" branch wt-clean-branch >/dev/null 2>&1
git -C "$PRIMARY" worktree add "$WT_CLEAN" wt-clean-branch >/dev/null 2>&1

# Residue worktree: clean tracked, has ignored residue (node_modules)
git -C "$PRIMARY" branch wt-residue-branch >/dev/null 2>&1
git -C "$PRIMARY" worktree add "$WT_RESIDUE" wt-residue-branch >/dev/null 2>&1
git -C "$WT_RESIDUE" config user.email "test@test.com"
git -C "$WT_RESIDUE" config user.name "Test"
echo "node_modules/" > "$WT_RESIDUE/.gitignore"
git -C "$WT_RESIDUE" add .gitignore >/dev/null 2>&1
git -C "$WT_RESIDUE" commit -m "add gitignore" >/dev/null 2>&1
mkdir -p "$WT_RESIDUE/node_modules/some-pkg"
echo "residue" > "$WT_RESIDUE/node_modules/some-pkg/index.js"
# Landed: the janitor removes only work that has reached the base.
git -C "$WT_RESIDUE" push -q origin HEAD:main >/dev/null 2>&1

# ─── Stub setup ───────────────────────────────────────────────────────────────
#
# One lsof stub serves every case. What it prints is read from files, so a case changes
# the machine it describes by writing a file rather than by building another stub
# directory: `-d cwd` invocations print $LSOF_CWD_FILE, every other invocation prints
# $LSOF_OPEN_FILE, and both exit $LSOF_RC.
#
# The default describes a live machine holding nothing of interest. It is not empty on
# purpose: every running system has at least one working directory, so an empty scan is
# a scan that did not work, and the janitor is required to treat it that way.

WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"

STUBS_IDLE="$TMPDIR_ROOT/stubs-idle"
mkdir -p "$STUBS_IDLE"
OSASCRIPT_LOG="$TMPDIR_ROOT/osascript.log"
LSOF_CWD_FILE="$TMPDIR_ROOT/lsof-cwd.txt"
LSOF_OPEN_FILE="$TMPDIR_ROOT/lsof-open.txt"
export LSOF_CWD_FILE LSOF_OPEN_FILE
lsof_default() {
  printf 'p1\nn/\n' > "$LSOF_CWD_FILE"
  printf 'p1\nn/dev/null\n' > "$LSOF_OPEN_FILE"
  export LSOF_RC=0
}
lsof_default

# osascript stub: capture calls to log file
cat > "$STUBS_IDLE/osascript" <<STUB
#!/usr/bin/env bash
printf "%s\n" "\$*" >> "${OSASCRIPT_LOG}"
STUB
chmod +x "$STUBS_IDLE/osascript"

# pgrep stub: no candidate pids (idle)
cat > "$STUBS_IDLE/pgrep" <<'STUB'
#!/usr/bin/env bash
exit 1
STUB
chmod +x "$STUBS_IDLE/pgrep"

cat > "$STUBS_IDLE/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" -d cwd "*) cat "$LSOF_CWD_FILE" ;;
  *) cat "$LSOF_OPEN_FILE" ;;
esac
exit "${LSOF_RC:-0}"
STUB
chmod +x "$STUBS_IDLE/lsof"

# No test may reach the real GitHub API. A case that wants a pull request writes one.
GH_PULLS_FILE="$TMPDIR_ROOT/gh-pulls.txt"
export GH_PULLS_FILE
cat > "$STUBS_IDLE/gh" <<'STUB'
#!/usr/bin/env bash
[ -s "$GH_PULLS_FILE" ] || exit 1
cat "$GH_PULLS_FILE"
STUB
chmod +x "$STUBS_IDLE/gh"

# ─── Env wiring ───────────────────────────────────────────────────────────────

export CC_WJ_ROOT="$TMPDIR_ROOT"
export CC_WJ_LOG="$TMPDIR_ROOT/wj.log"
export CC_WJ_STATE_DIR="$TMPDIR_ROOT/state"
# The order and cursor cases here are path-order cases; largest first has its own suite
# (tests/worktree-janitor-order.sh), and neither order changes what is kept.
export CC_WJ_ORDER=path
export CC_WJ_NOTIFY_MIN_GB=0
export CC_WJ_COOLDOWN_SECS=0
# Keep these holder/race fixtures isolated from the developer machine's live harness
# registries. Shared-session behavior has its own focused suite.
export CC_WJ_CLAUDE_SESSIONS="$TMPDIR_ROOT/no-claude-sessions"
export CC_WJ_CLAUDE_PROJECTS="$TMPDIR_ROOT/no-claude-projects"
export CC_WJ_CODEX_LOCKS="$TMPDIR_ROOT/no-codex-locks"
export CC_WJ_CODEX_STATE_DB="$TMPDIR_ROOT/no-codex-state.sqlite"
# Never the developer's own archive, whatever a case declares.
export CC_WJ_ARCHIVE_DIR="$TMPDIR_ROOT/no-archive"
# Fixtures are created seconds before they are judged. The idle gate has its own cases
# below; everywhere else it is set to a window nothing can fall inside.
export CC_WJ_IDLE_HOURS=0
# Never the developer's own launchd agents; the cases that read plists point this at a fixture.
export CC_WJ_LAUNCHD_DIRS="$TMPDIR_ROOT/no-launchd-agents"
# The disk pressure tier reads this host's real free space, so it is off here and turned
# on only by its own cases.
export CC_WJ_PRESSURE_FREE_GB=off
# This suite judges the landed-only policy; pushed-work reclamation (CC_WJ_RECLAIM_PUSHED) has
# its own suite, tests/worktree-janitor-reclaim.sh, and would turn this suite's dirty fixture
# (whose HEAD is on origin/main) into a wip push.
export CC_WJ_RECLAIM_PUSHED=0
# Never this machine's LaunchAgents: a plist there is a veto the fixtures did not write. The
# launchd cases below point the scan at plists they write themselves.
export CC_WJ_LAUNCHAGENTS_DIRS="$TMPDIR_ROOT/no-launchagents"

# ─── Runner helpers ───────────────────────────────────────────────────────────

_wj_idle() {
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" "$@" 2>&1
}

# Physical path, the form lsof reports: on macOS mktemp answers under /var and lsof
# under /private/var.
phys() { (cd -P "$1" 2>/dev/null && pwd); }

# ─── Test 1: inventory lists all worktrees with correct dirty counts ──────────

OUT1="$TMPDIR_ROOT/out1.txt"
_wj_idle --repo "$PRIMARY" > "$OUT1"

expect_yes "inventory: wt-dirty path present" \
  file_has "$OUT1" "wt-dirty"

expect_yes "inventory: wt-clean path present" \
  file_has "$OUT1" "wt-clean"

expect_yes "inventory: wt-residue path present" \
  file_has "$OUT1" "wt-residue"

expect_yes "inventory: wt-dirty shows dirty=1" \
  file_after "$OUT1" "wt-dirty" 3 "dirty=1"

expect_yes "inventory: wt-clean shows dirty=0" \
  file_after "$OUT1" "wt-clean" 3 "dirty=0"

# ─── Test 2: dirty → KEEP in report mode ─────────────────────────────────────

expect_yes "dirty: classified KEEP(unrebuildable=...) in report mode" \
  file_after "$OUT1" "wt-dirty" 4 "KEEP(unrebuildable="

# ─── Test 3: active-cwd → KEEP ────────────────────────────────────────────────

printf 'p1\nn/\np12345\nn%s\n' "$(phys "$WT_CLEAN")" > "$LSOF_CWD_FILE"
OUT3="$TMPDIR_ROOT/out3.txt"
_wj_idle --repo "$PRIMARY" > "$OUT3"
lsof_default

expect_yes "active-cwd: wt-clean is KEEP(active-session)" \
  file_after "$OUT3" "wt-clean" 4 "KEEP(active-session)"

# ─── Test 4: lsof failure → conservative KEEP ────────────────────────────────

export LSOF_RC=1
: > "$LSOF_CWD_FILE"
OUT4="$TMPDIR_ROOT/out4.txt"
_wj_idle --repo "$PRIMARY" > "$OUT4"
lsof_default

expect_yes "lsof-fail: wt-clean conservatively KEEP(active-session)" \
  file_after "$OUT4" "wt-clean" 4 "KEEP(active-session)"

# An empty scan that exits 0 is the same failure wearing a success status. Every live
# system has at least this shell's working directory, so "no lines" means the scan saw
# nothing, not that nothing is there.
: > "$LSOF_CWD_FILE"
OUT4B="$TMPDIR_ROOT/out4b.txt"
_wj_idle --repo "$PRIMARY" > "$OUT4B"
lsof_default

expect_yes "an empty cwd scan with status 0 still keeps every worktree" \
  file_after "$OUT4B" "wt-clean" 4 "KEEP(active-session)"

# ─── A session rarely stands in the worktree it edits ────────────────────────
#
# Claude Code and Codex drive a task worktree through `git -C` and absolute paths while
# their own cwd is the primary checkout. The only holder check used to be the cwd of a
# `pgrep` subset, so a worktree with an editor or a dev server holding files in it read
# as unheld. Held by an open file alone, it must be kept.

printf 'p1\nn/\np777\nn%s/server.log\n' "$(phys "$WT_CLEAN")" > "$LSOF_OPEN_FILE"
OUT_OPEN="$TMPDIR_ROOT/out-open.txt"
_wj_idle --repo "$PRIMARY" > "$OUT_OPEN"
lsof_default

expect_yes "a file held open inside a worktree keeps it" \
  file_after "$OUT_OPEN" "wt-clean" 4 "KEEP(active-session)"

# A failed open-file scan cannot show a worktree unheld either, even when the cwd scan
# worked.
: > "$LSOF_OPEN_FILE"
OUT_OPEN_FAIL="$TMPDIR_ROOT/out-open-fail.txt"
_wj_idle --repo "$PRIMARY" > "$OUT_OPEN_FAIL"
lsof_default

expect_yes "an empty open-file scan keeps every worktree" \
  file_after "$OUT_OPEN_FAIL" "wt-clean" 4 "KEEP(active-session)"

# ─── A launchd job holds its files only between ticks ────────────────────────
#
# 2026-10-15: a StartInterval agent ran a script inside a pushed task worktree every 60 s.
# No process held the path between ticks, so the sweep removed it and the job failed for
# 16 hours. A path a launchd agent plist names counts as held.

LAUNCHD_DIR="$TMPDIR_ROOT/launchd-agents"
mkdir -p "$LAUNCHD_DIR"
write_plist() { # <file> <path named by ProgramArguments>
  cat > "$1" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>test.job</string>
<key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>$2</string></array>
<key>StartInterval</key><integer>60</integer>
</dict></plist>
PLIST
}

write_plist "$LAUNCHD_DIR/other.plist" "$TMPDIR_ROOT/elsewhere/job.py"
OUT_LD_CTL="$TMPDIR_ROOT/out-ld-ctl.txt"
CC_WJ_LAUNCHD_DIRS="$LAUNCHD_DIR" _wj_idle --repo "$PRIMARY" > "$OUT_LD_CTL"
expect_yes "a launchd plist naming another path leaves a worktree removable" \
  file_after "$OUT_LD_CTL" "wt-clean" 4 "REMOVABLE"

# Spelled as its author typed it (/var/...), not as lsof reports it (/private/var/...).
write_plist "$LAUNCHD_DIR/job.plist" "$WT_CLEAN/mac_feed.py"
plutil -convert binary1 "$LAUNCHD_DIR/job.plist" 2>/dev/null || true
OUT_LD="$TMPDIR_ROOT/out-ld.txt"
CC_WJ_LAUNCHD_DIRS="$LAUNCHD_DIR" _wj_idle --repo "$PRIMARY" > "$OUT_LD"
expect_yes "a path named by a launchd agent plist keeps the worktree" \
  file_after "$OUT_LD" "wt-clean" 4 "KEEP(active-session)"

printf 'not a plist' > "$LAUNCHD_DIR/broken.plist"
rm -f "$LAUNCHD_DIR/job.plist"
OUT_LD_BAD="$TMPDIR_ROOT/out-ld-bad.txt"
CC_WJ_LAUNCHD_DIRS="$LAUNCHD_DIR" _wj_idle --repo "$PRIMARY" > "$OUT_LD_BAD"
expect_yes "an unreadable plist neither fails the scan nor keeps a worktree" \
  file_after "$OUT_LD_BAD" "wt-clean" 4 "REMOVABLE"

# ─── Idle is measured, not assumed ───────────────────────────────────────────
#
# Clean, unheld and landed are all true of a worktree committed to a minute ago. The
# fixtures were written seconds ago, so under the configured window they are kept.

OUT_RECENT="$TMPDIR_ROOT/out-recent.txt"
CC_WJ_IDLE_HOURS=6 _wj_idle --repo "$PRIMARY" > "$OUT_RECENT"

expect_yes "a worktree touched within the idle window is KEEP(recent-activity)" \
  file_after "$OUT_RECENT" "wt-clean" 4 "KEEP(recent-activity)"

# A malformed window used to be the way a reclaimer silently reclaimed nothing for a
# week. Here it refuses to run at all, loudly, and removes nothing.
expect_no "a malformed CC_WJ_IDLE_HOURS fails the run" \
  env CC_WJ_IDLE_HOURS=off PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$PRIMARY" --apply

expect_yes "and the malformed run removed nothing" \
  test -d "$WT_CLEAN"

expect_no "a zero CC_WJ_GIT_STATUS_TIMEOUT_SECONDS fails before scanning" \
  env CC_WJ_GIT_STATUS_TIMEOUT_SECONDS=0 PATH="$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$PRIMARY" --apply

expect_yes "and the invalid status bound removed nothing" \
  test -d "$WT_CLEAN"

expect_no "a zero CC_WJ_FETCH_TIMEOUT_SECONDS fails before scanning" \
  env CC_WJ_FETCH_TIMEOUT_SECONDS=0 PATH="$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$PRIMARY" --apply

expect_yes "and the invalid fetch bound removed nothing" \
  test -d "$WT_CLEAN"

# ─── Test 5: default (no --apply) removes nothing ────────────────────────────

# Confirm fixtures are intact before apply
expect_yes "dry-run: wt-clean exists before apply" \
  test -d "$WT_CLEAN"

expect_yes "dry-run: wt-residue exists before apply" \
  test -d "$WT_RESIDUE"

expect_yes "dry-run: output mentions dry-run" \
  file_has "$OUT1" "dry-run"

# ─── Test 6: --apply removes clean idle and residue; leaves dirty intact ──────

OUT6="$TMPDIR_ROOT/out6.txt"
_wj_idle --repo "$PRIMARY" --apply > "$OUT6"

# 6a: clean worktree removed
expect_no "apply: wt-clean directory removed" \
  test -d "$WT_CLEAN"

# 6b: residue worktree removed via force-fallback
expect_no "apply: wt-residue directory removed with its ignored cache" \
  test -d "$WT_RESIDUE"

# 6c: prune ran — removed worktrees absent from list
WT_LIST="$TMPDIR_ROOT/wt-list.txt"
git -C "$PRIMARY" worktree list > "$WT_LIST" 2>&1

expect_no "apply: wt-clean absent from git worktree list after prune" \
  file_has "$WT_LIST" "wt-clean"

expect_no "apply: wt-residue absent from git worktree list after prune" \
  file_has "$WT_LIST" "wt-residue"

# 6d: apply summary shows at least 1 removal
expect_yes "apply: summary shows removed count >= 1" \
  file_has "$OUT6" "removed=[1-9]"

# 6e: dirty KEEP verified — dirty worktree dir intact after apply
expect_yes "apply: dirty worktree intact (KEEP honoured)" \
  test -d "$WT_DIRTY"

# ─── Test 7: branch refs survive worktree removal ────────────────────────────

expect_yes "branch wt-clean-branch ref still exists" \
  git -C "$PRIMARY" rev-parse --verify wt-clean-branch >/dev/null 2>&1

expect_yes "branch wt-residue-branch ref still exists" \
  git -C "$PRIMARY" rev-parse --verify wt-residue-branch >/dev/null 2>&1

# ─── Test 9: osascript notification fires on --apply ─────────────────────────

# The apply run above should have invoked osascript (CC_WJ_NOTIFY_MIN_GB=0,
# CC_WJ_COOLDOWN_SECS=0). The stub wrote to OSASCRIPT_LOG.
expect_yes "osascript notification triggered on apply" \
  test -s "$OSASCRIPT_LOG"

# ─── Report-only must not mutate the repository ──────────────────────────────
#
# `git worktree prune` removes administrative records, and this script's own usage says
# removal needs --apply. Running it from a report made the default mode mutate the
# repository it was only supposed to describe. That became load-bearing once the
# scheduled agent landed: an agent that never passes --apply was deleting metadata daily
# under the name "report-only".

PRUNE_REPO="$TMPDIR_ROOT/prune-probe"
mkdir -p "$PRUNE_REPO"
git -C "$PRUNE_REPO" init -q 2>/dev/null
git -C "$PRUNE_REPO" -c user.email=t@t -c user.name=t commit -q --allow-empty -m init 2>/dev/null
git -C "$PRUNE_REPO" worktree add -q "$TMPDIR_ROOT/prune-probe-wt" -b probe 2>/dev/null
# The worktree directory disappears; its administrative record must survive a report.
rm -rf "$TMPDIR_ROOT/prune-probe-wt"
ADMIN_DIR="$PRUNE_REPO/.git/worktrees/prune-probe-wt"

PATH="$STUBS_IDLE:$PATH" bash "$WJ" \
  --repo "$PRUNE_REPO" >/dev/null 2>&1

expect_yes "report-only leaves the administrative record for a missing worktree" \
  test -d "$ADMIN_DIR"

PATH="$STUBS_IDLE:$PATH" bash "$WJ" \
  --apply --repo "$PRUNE_REPO" >/dev/null 2>&1

expect_no "--apply does remove it, so the capability is not merely disabled" \
  test -d "$ADMIN_DIR"

# ─── The report-only path bounds the scheduled agent's launchd logs ──────────
#
# A report never calls `_cc_wj_log_write` - every call site is in removal, pruning, or the
# apply-only summary - so bounding from there was unreachable for the one caller that
# writes these files daily.

WJ_HOME="$TMPDIR_ROOT/fakehome"
AGENT_LOG_DIR="$WJ_HOME/.cc-reaper/logs"
mkdir -p "$AGENT_LOG_DIR"
BIG_LOG="$AGENT_LOG_DIR/launchd-worktree-janitor-stdout.log"
head -c 2000000 /dev/zero | tr '\0' 'x' > "$BIG_LOG"

HOME="$WJ_HOME" PATH="$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$PRUNE_REPO" >/dev/null 2>&1

expect_yes "report-only bounds the scheduled agent's stdout log" \
  bash -c '[ "$(wc -c < "$1")" -le 1048576 ]' _ "$BIG_LOG"

SCHEDULED_EVIDENCE="$(HOME="$WJ_HOME" PATH="$STUBS_IDLE:$PATH" \
  bash "$WJ" --scheduled --repo "$PRUNE_REPO" 2>&1)"
if printf '%s\n' "$SCHEDULED_EVIDENCE" | grep -Eq '^== worktree-janitor scheduled sweep started .* pid=[0-9]+$' &&
   printf '%s\n' "$SCHEDULED_EVIDENCE" | grep -Eq '^== worktree-janitor scheduled sweep ended .* elapsed=[0-9]+s status=0$'; then
  printf 'ok - a scheduled run records start/end, pid, elapsed time and status\n'
else
  printf 'not ok - a scheduled run records start/end, pid, elapsed time and status\n'
  printf '# scheduled output: %s\n' "$SCHEDULED_EVIDENCE"
  failures=$((failures + 1))
fi


# ─── Blind roots, and the difference between absent and denied ────────────────
#
# The reported failure: the single default root `~/Documents/GitHub` did not exist on
# the host, so discovery found nothing, printed "no repos found" and exited 0 - the
# same output and status as a machine with nothing to clean, while 34 GB of stale
# worktrees sat under two roots the default never named.

# Denial is simulated with a stubbed `find`, not with `chmod 000`. Run as UID 0 -
# ordinary in container CI - mode bits deny nothing: `[ -r ]`, `[ -x ]` and `find` all
# succeed, and both assertions below fail while the implementation is correct. A test
# that only passes for unprivileged users is not a test of this code.
BLIND_ROOT="$TMPDIR_ROOT/blindroots"
mkdir -p "$BLIND_ROOT/denied"
FIND_STUB_WJ="$TMPDIR_ROOT/stub-find-wj"
mkdir -p "$FIND_STUB_WJ"
printf '#!/bin/sh\necho "find: permission denied" >&2\nexit 1\n' > "$FIND_STUB_WJ/find"
chmod +x "$FIND_STUB_WJ/find"

expect_yes "an absent root is a skip, not a failure" \
  bash -c 'CC_WJ_ROOT=/nope/does/not/exist CC_WJ_HARNESS_ROOTS="$2/no-harness" bash "$1" >/dev/null 2>&1' _ "$WJ" "$TMPDIR_ROOT"

expect_no "a root that exists and cannot be listed fails the run" \
  bash -c 'PATH="$3:$PATH" CC_WJ_ROOT="$2/denied" bash "$1" >/dev/null 2>&1' \
    _ "$WJ" "$BLIND_ROOT" "$FIND_STUB_WJ"

expect_yes "a denied root says so rather than reporting an empty scan" \
  bash -c 'out=$(PATH="$3:$PATH" CC_WJ_ROOT="$2/denied" bash "$1" 2>&1); printf "%s\\n" "$out" | grep -q "could not be listed\\|cannot be read"' \
    _ "$WJ" "$BLIND_ROOT" "$FIND_STUB_WJ"

# The wording, not just the fact. A denial that says "needs Full Disk Access" without
# naming the binary is what sent a real grant to a terminal that already had one, while
# the binary launchd spawns stayed absent from the TCC database - measured 2026-09-01.
expect_yes "a denied root names the binary to grant, not a description" \
  bash -c 'out=$(PATH="$3:$PATH" CC_WJ_ROOT="$2/denied" bash "$1" 2>&1);
           printf "%s\\n" "$out" | grep -q "THIS binary: /" &&
           printf "%s\\n" "$out" | grep -q "Cmd-Shift-G" &&
           ! printf "%s\\n" "$out" | grep -q "the program in the plist"' \
    _ "$WJ" "$BLIND_ROOT" "$FIND_STUB_WJ"

# The trade-off and the alternative travel with it, or the message reads as an
# instruction to grant rather than a decision to make. install.sh has said both since it
# was written; this is the copy the operator sees when it actually bites.
expect_yes "a denied root carries the trade-off and the alternative" \
  bash -c 'out=$(PATH="$3:$PATH" CC_WJ_ROOT="$2/denied" bash "$1" 2>&1);
           printf "%s\\n" "$out" | grep -q "EVERY bash script" &&
           printf "%s\\n" "$out" | grep -q "outside those three"' \
    _ "$WJ" "$BLIND_ROOT" "$FIND_STUB_WJ"

expect_yes "roots are plural" \
  bash -c 'CC_WJ_ROOT="/nope/a:/nope/b" CC_WJ_HARNESS_ROOTS="$2/no-harness" bash "$1" 2>&1 | grep -q "/nope/a,/nope/b"' \
    _ "$WJ" "$TMPDIR_ROOT"


# ─── A detached HEAD is the one removal this script cannot undo ───────────────
#
# Removal takes the checkout and leaves the branch, so commits on a branch survive it
# whether or not a remote has them. On a detached HEAD nothing references them
# afterwards. The push state was already measured and printed here, and then never
# consulted by the classifier.

# `expect_yes` runs its command in this shell, so the classifier is sourced once here
# and called directly - no subshell to lose the function in.
# shellcheck source=../shell/worktree-janitor.sh
source "$WJ"

# ─── Ignored content is what a removal actually destroys ─────────────────────
#
# Removing a worktree deletes its ignored content along with the checkout, and plain
# `--porcelain` shows none of it. The gate was measuring the wrong thing: on the
# reporting host 29 worktrees were REMOVABLE and 28 of them held ignored content the
# report never mentioned. Anything not known to be rebuildable now keeps the tree.

IGN_ROOT="$TMPDIR_ROOT/ignored"
mkdir -p "$IGN_ROOT"
make_ign_repo() {
  # Two declarations, not one: under `set -u` the right-hand sides of a single
  # `local a=$1 b="$a"` are expanded before either name is bound.
  local name=$1
  local r="$IGN_ROOT/$name"
  mkdir -p "$r"
  git -C "$r" init -q 2>/dev/null
  git -C "$r" config user.email t@t; git -C "$r" config user.name t
  printf 'node_modules/\n.env\nnext-env.d.ts\nblobs/\n' > "$r/.gitignore"
  echo x > "$r/README"
  git -C "$r" add -A >/dev/null 2>&1
  git -C "$r" commit -qm base >/dev/null 2>&1
  echo "$r"
}

R_CACHE=$(make_ign_repo cache); mkdir -p "$R_CACHE/node_modules/p"; echo 1 > "$R_CACHE/node_modules/p/i.js"
R_ENV=$(make_ign_repo env);     printf 'SECRET=1\n' > "$R_ENV/.env"
R_GEN=$(make_ign_repo gen);     echo '/// ref' > "$R_GEN/next-env.d.ts"
R_UNK=$(make_ign_repo unk);     mkdir -p "$R_UNK/blobs"; echo 1 > "$R_UNK/blobs/x.bin"
# Reproducing the measured shape exactly, because two easier fixtures test nothing:
#
#  - the link's parent must hold TRACKED files. git collapses a wholly-ignored
#    directory to a single `dir/` line and never names what is inside it, so with no
#    sources beside the link the entry under test does not appear at all.
#  - the ignore rule must be `node_modules`, not `node_modules/`. A trailing slash
#    matches directories only, and a symlink is not a directory - it then arrives as
#    `?? b/node_modules`, an untracked entry, which is a different class this gate
#    deliberately treats as real work.
#
# Both hold in the repository this came from, where porcelain emits exactly
# `!! web/shared/node_modules` for `web/shared/node_modules -> ../next/node_modules`.
R_LINK=$(make_ign_repo link)
printf 'node_modules\n' > "$R_LINK/.gitignore"
mkdir -p "$R_LINK/web/next" "$R_LINK/web/shared"
echo 'export const a = 1' > "$R_LINK/web/next/app.ts"
echo 'export const b = 1' > "$R_LINK/web/shared/src.ts"
git -C "$R_LINK" add -A >/dev/null 2>&1
git -C "$R_LINK" commit -qm sources >/dev/null 2>&1
mkdir -p "$R_LINK/web/next/node_modules"; echo 1 > "$R_LINK/web/next/node_modules/i.js"
ln -s ../next/node_modules "$R_LINK/web/shared/node_modules"

# The fixture is only evidence if it produces the shape it claims to. A silent
# mismatch here would let the gate regress while this file still reported "ok".
expect_yes "the symlink fixture reproduces the measured porcelain shape" \
  bash -c 'git -C "$1" status --porcelain --ignored | grep -qx "!! web/shared/node_modules"' \
    _ "$R_LINK"

undiscounted_is() {
  local repo="$1" want="$2" got
  got="$(_cc_wj_undiscounted_count "$repo")"
  [ "$got" = "$want" ] || { printf "       got %s, want %s\n" "$got" "$want" >&2; return 1; }
}

# An entry on the list is a claim that losing it is safe, so the list is tested from
# both ends: a cache is discounted, and a local database that merely looks like
# tooling is not.
R_WRANGLER=$(make_ign_repo wrangler)
printf 'node_modules\n.env\n.wrangler/\n' > "$R_WRANGLER/.gitignore"
# Committed, or the modified .gitignore is itself an undiscounted change and the
# count says 2 for a reason that has nothing to do with what is under test.
git -C "$R_WRANGLER" add -A >/dev/null 2>&1
git -C "$R_WRANGLER" commit -qm "ignore wrangler" >/dev/null 2>&1
mkdir -p "$R_WRANGLER/.wrangler/state/v3/d1"
echo "local data" > "$R_WRANGLER/.wrangler/state/v3/d1/db.sqlite"

expect_yes "a package cache is discounted"                 undiscounted_is "$R_CACHE" 0
expect_yes "local wrangler state is NOT discounted"        undiscounted_is "$R_WRANGLER" 1

# ── sourced from zsh, which this file advertises and which reserves names ────
#
# `status` is READ-ONLY in zsh. `local status` aborts the function before git runs,
# the dirty field comes back empty, the tab-separated inventory line shifts by one,
# and `--apply` then classifies a worktree holding ignored local data as REMOVABLE.
# bash cannot see this at all, so only a zsh run can.
if command -v zsh >/dev/null 2>&1; then
  zsh_counts_the_same() {
    local b z
    b="$(bash -c 'source "$1" >/dev/null 2>&1; _cc_wj_undiscounted_count "$2"' \
         _ "$WJ" "$R_ENV" 2>/dev/null)"
    z="$(zsh -c 'source "$1" >/dev/null 2>&1; _cc_wj_undiscounted_count "$2"' \
         _ "$WJ" "$R_ENV" 2>/dev/null)"
    [ -n "$z" ] && [ "$b" = "$z" ]
  }
  expect_yes "sourced from zsh, the dirty gate answers the same as bash" \
    zsh_counts_the_same
else
  printf "ok - zsh not installed, reserved-name case skipped\n"
fi
expect_yes "a generated file is discounted"                undiscounted_is "$R_GEN" 0
expect_yes "a symlink to a cache is discounted"            undiscounted_is "$R_LINK" 0
expect_yes "an ignored .env keeps the worktree"            undiscounted_is "$R_ENV" 1
expect_yes "unknown ignored content keeps the worktree"    undiscounted_is "$R_UNK" 1
expect_yes "an unreadable repo counts as dirty, not clean" undiscounted_is "$IGN_ROOT/nope" 1


# ─── The classifier: every unanswered gate keeps ─────────────────────────────

# `expect_yes` runs its command in THIS shell, so a helper works and `bash -c` does not:
# a fresh bash inherits no function definitions, and every assertion written that way fails
# for a reason that has nothing to do with the thing under test.
idle_is() { [ "$(_cc_wj_idle "$2" "$3")" = "$1" ]; }
nopr_is() { [ "$(_cc_wj_never_had_pr "$2")" = "$1" ]; }

classify7_is() {
  local want="$1" got; shift
  got="$(_cc_wj_classify /wt "$@")"
  [ "$got" = "$want" ] || { printf "       got %s, want %s\n" "$got" "$want" >&2; return 1; }
}

expect_yes "a clean, unheld, idle, landed branch is removable" \
  classify7_is REMOVABLE 0 no yes task/x ancestor yes
# Superseded: "an unpushed branch is still removable - the branch keeps the commits".
# The branch still keeps them; an unlanded worktree is now also the checkout somebody is
# working in, and it is kept.
expect_yes "an unlanded branch is kept, although its branch would keep the commits" \
  classify7_is "KEEP(unlanded)" 0 no yes task/unpushed no yes
# The idle predicate, on the layout it actually runs against. A LINKED worktree keeps its
# git dir outside the checkout, so what the predicate names explicitly is all it sees --
# which is why naming the reflog was load-bearing and wrong. Measured 2026-09-20: 108 of
# 114 worktrees on the reporting host shared one reflog timestamp to the minute, because
# git rewrites every worktree's reflog in a single maintenance pass. Four consecutive
# scheduled sweeps removed nothing.
IDLE_M="$(mktemp -d)"
git -C "$IDLE_M" init -q 2>/dev/null
git -C "$IDLE_M" -c user.email=t@t -c user.name=t commit -q --allow-empty -m x 2>/dev/null
IDLE_W="$IDLE_M-wt"
git -C "$IDLE_M" worktree add -q -b idle-probe "$IDLE_W" 2>/dev/null
IDLE_GD="$(git -C "$IDLE_W" rev-parse --absolute-git-dir 2>/dev/null)"
find -H "$IDLE_W" "$IDLE_GD/HEAD" "$IDLE_GD/index" -exec touch -t 202609010000 {} + 2>/dev/null
expect_yes "a worktree nobody touched is idle" \
  idle_is yes "$IDLE_W" 12
touch "$IDLE_GD/logs/HEAD" "$IDLE_GD/logs" 2>/dev/null
expect_yes "reflog churn is not activity, or one gc pass un-idles every worktree at once" \
  idle_is yes "$IDLE_W" 12
touch "$IDLE_GD/index" 2>/dev/null
expect_yes "a touched index is activity" \
  idle_is no "$IDLE_W" 12
touch -t 202609010000 "$IDLE_GD/index" 2>/dev/null
touch "$IDLE_W/somefile" 2>/dev/null
expect_yes "a touched file in the checkout is activity" \
  idle_is no "$IDLE_W" 12
touch -t 202609010000 "$IDLE_W/somefile" 2>/dev/null
# Regenerable trees are not where anybody works, and walking them was most of the sweep:
# 115k files in web/next/node_modules made each idle check 1.2-3.1 s, up to five per
# worktree, and the 1800 s removal phase left 75 of 153 trees unexamined (2026-10-29).
mkdir -p "$IDLE_W/web/node_modules/pkg" "$IDLE_W/.next/cache" "$IDLE_W/.venv/lib" 2>/dev/null
touch "$IDLE_W/web/node_modules/pkg/index.js" "$IDLE_W/.next/cache/x" "$IDLE_W/.venv/lib/y" 2>/dev/null
touch -t 202609010000 "$IDLE_W/web" "$IDLE_W/web/node_modules" "$IDLE_W/.next" "$IDLE_W/.venv" "$IDLE_W" 2>/dev/null
expect_yes "a write inside node_modules, .next or .venv alone is not activity" \
  idle_is yes "$IDLE_W" 12
touch "$IDLE_W/web/package.json" 2>/dev/null
expect_yes "a source file next to node_modules is still activity" \
  idle_is no "$IDLE_W" 12
rm -rf "$IDLE_M" "$IDLE_W"

# The probe behind that ninth argument. Its whole value is its `yes`, so every way of
# learning nothing has to answer `no`: this is the gate standing between "nobody ever
# opened a pull request for this" and "the question could not be asked".
NOPR_TMP="$(mktemp -d)"
git -C "$NOPR_TMP" init -q 2>/dev/null
git -C "$NOPR_TMP" -c user.email=t@t -c user.name=t commit -q --allow-empty -m x 2>/dev/null
expect_yes "a worktree with no remote cannot be called abandoned" \
  nopr_is no "$NOPR_TMP"
git -C "$NOPR_TMP" remote add origin "not a url" 2>/dev/null
expect_yes "a remote that does not parse cannot be called abandoned" \
  nopr_is no "$NOPR_TMP"
git -C "$NOPR_TMP" remote set-url origin https://github.com/theQuert/cc-reaper.git 2>/dev/null
git -C "$NOPR_TMP" checkout -q --detach 2>/dev/null
expect_yes "a detached HEAD cannot be called abandoned" \
  nopr_is no "$NOPR_TMP"
rm -rf "$NOPR_TMP"

# The three cases above all assert `no`, which a function that only ever says `no` would
# also satisfy. This is the pair that proves it discriminates: a branch name taken from a
# real pull request at run time (so it cannot go stale) against one that has never existed.
# Skipped, loudly, when the API cannot be reached -- a network failure must not read as a
# passing calibration.
if command -v gh >/dev/null 2>&1 &&
   NOPR_BRANCH="$(gh pr list --repo theQuert/cc-reaper --state all --limit 1 --json headRefName --jq '.[0].headRefName' 2>/dev/null)" &&
   [ -n "$NOPR_BRANCH" ]; then
  NOPR_TMP2="$(mktemp -d)"
  git -C "$NOPR_TMP2" init -q -b "$NOPR_BRANCH" 2>/dev/null
  git -C "$NOPR_TMP2" -c user.email=t@t -c user.name=t commit -q --allow-empty -m x 2>/dev/null
  git -C "$NOPR_TMP2" remote add origin https://github.com/theQuert/cc-reaper.git 2>/dev/null
  expect_yes "a branch that HAS a pull request is not abandoned" \
    nopr_is no "$NOPR_TMP2"
  git -C "$NOPR_TMP2" branch -m cc-reaper-branch-that-has-never-existed-probe 2>/dev/null
  expect_yes "a branch that never had one is abandoned, so the probe discriminates" \
    nopr_is yes "$NOPR_TMP2"
  rm -rf "$NOPR_TMP2"
else
  printf "not ok - the no-pull-request probe could not be calibrated (gh unavailable)\n"
  failures=$((failures + 1))
fi

# `abandoned` is the NINTH argument, so every case below passes the lease slot explicitly.
# It answers a different question from `landed`: not "did this arrive at the base yet" but
# "is anything on its way at all". Only a confirmed no-pull-request-ever may turn it on, and
# the four negative cases are the point -- it unblocks the landed gate and nothing else.
expect_yes "an unlanded branch that never had a pull request and sat out the long window is removable" \
  classify7_is REMOVABLE 0 no yes task/abandoned no yes no yes
expect_yes "an unlanded branch is kept when the pull-request probe could not answer" \
  classify7_is "KEEP(unlanded)" 0 no yes task/unknown no yes no no
expect_yes "abandoned does not override a dirty worktree" \
  classify7_is "KEEP(unrebuildable=2)" 2 no yes task/abandoned no yes no yes
expect_yes "abandoned does not override an active session" \
  classify7_is "KEEP(active-session)" 0 yes yes task/abandoned no yes no yes
expect_yes "abandoned does not override a worktree that is not idle" \
  classify7_is "KEEP(recent-activity)" 0 no yes task/abandoned no no no yes
expect_yes "an abandoned detached HEAD is kept, because nothing would reference its commits" \
  classify7_is "KEEP(detached-head)" 0 no yes "(detached)" no yes no yes
expect_yes "a base that was not fetched keeps" \
  classify7_is "KEEP(base-unfetched)" 0 no yes task/x unfetched yes
expect_yes "a landed but recently modified worktree is kept" \
  classify7_is "KEEP(recent-activity)" 0 no yes task/x content no
expect_yes "an idle test that could not run keeps" \
  classify7_is "KEEP(idle-unknown)" 0 no yes task/x pr unknown
expect_yes "a detached HEAD landed only by content is kept" \
  classify7_is "KEEP(detached-head)" 0 no yes "(detached)" content yes
expect_yes "a detached HEAD landed by ancestry is removable" \
  classify7_is REMOVABLE 0 no yes "(detached)" ancestor yes
# The tenth argument: a ref that contains the detached HEAD keeps its commits after removal.
expect_yes "an idle detached HEAD a ref contains is removable" \
  classify7_is REMOVABLE 0 no yes "(detached)" no yes no yes yes
expect_yes "a detached HEAD landed by content that a ref contains is removable" \
  classify7_is REMOVABLE 0 no yes "(detached)" content yes no no yes
expect_yes "a contained detached HEAD that is not abandoned stays unlanded" \
  classify7_is "KEEP(unlanded)" 0 no yes "(detached)" no yes no no yes
expect_yes "a contained detached HEAD that is not idle is kept" \
  classify7_is "KEEP(recent-activity)" 0 no yes "(detached)" no no no yes yes
expect_yes "containment does not override a dirty detached HEAD" \
  classify7_is "KEEP(unrebuildable=1)" 1 no yes "(detached)" no yes no yes yes

# _cc_wj_referenced, against real refs.
REF_TMP="$(mktemp -d)"
git -C "$REF_TMP" init -q -b main 2>/dev/null
git -C "$REF_TMP" -c user.email=t@t -c user.name=t commit -q --allow-empty -m a 2>/dev/null
git -C "$REF_TMP" checkout -q --detach 2>/dev/null
expect_yes "a detached HEAD on a branch is referenced" \
  test "$(_cc_wj_referenced "$REF_TMP")" = yes
git -C "$REF_TMP" -c user.email=t@t -c user.name=t commit -q --allow-empty -m loose 2>/dev/null
expect_yes "a commit made on the detached HEAD is not" \
  test "$(_cc_wj_referenced "$REF_TMP")" = no
git -C "$REF_TMP" update-ref refs/remotes/origin/keep HEAD
expect_yes "until a remote-tracking ref contains it" \
  test "$(_cc_wj_referenced "$REF_TMP")" = yes
expect_yes "a directory that is not a repository is not referenced" \
  test "$(_cc_wj_referenced "$REF_TMP/nope")" = no
rm -rf "$REF_TMP"
expect_yes "an empty landed answer is not a yes" \
  classify7_is "KEEP(unlanded)" 0 no yes task/x "" yes
expect_yes "an empty idle answer is not a yes" \
  classify7_is "KEEP(idle-unknown)" 0 no yes task/x ancestor ""
# `[ "" -gt 0 ]` is false, so a "greater than zero" test passes an empty count. An empty
# count is what a failed read looks like.
expect_yes "an empty dirty count is not clean" \
  classify7_is "KEEP(unrebuildable=)" "" no yes task/x ancestor yes
expect_yes "an empty active answer is not unheld" \
  classify7_is "KEEP(active-session)" 0 "" yes task/x ancestor yes

# ─── Landed, proven against the fetched base ─────────────────────────────────

L_ROOT="$TMPDIR_ROOT/landed"
mkdir -p "$L_ROOT"
L_ORIGIN="$L_ROOT/origin.git"
L_PRIMARY="$L_ROOT/primary"
git init -q --bare "$L_ORIGIN" -b main
git clone -q "$L_ORIGIN" "$L_PRIMARY" 2>/dev/null
lgit() { git -C "$L_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
echo base > "$L_PRIMARY/README"; lgit add README; lgit commit -qm base; lgit push -q origin main

# Work that never reached the base.
lgit worktree add -q "$L_ROOT/wt-unlanded" -b unlanded 2>/dev/null
echo wip > "$L_ROOT/wt-unlanded/wip.txt"
git -C "$L_ROOT/wt-unlanded" -c user.email=t@t -c user.name=t add wip.txt
git -C "$L_ROOT/wt-unlanded" -c user.email=t@t -c user.name=t commit -qm wip

# Squash-merged: the same change reached main as a different commit, and main moved on.
lgit worktree add -q "$L_ROOT/wt-squash" -b squash 2>/dev/null
echo s > "$L_ROOT/wt-squash/s.txt"
git -C "$L_ROOT/wt-squash" -c user.email=t@t -c user.name=t add s.txt
git -C "$L_ROOT/wt-squash" -c user.email=t@t -c user.name=t commit -qm "add s"
SQUASH_HEAD="$(git -C "$L_ROOT/wt-squash" rev-parse HEAD)"
echo s > "$L_PRIMARY/s.txt"; lgit add s.txt; lgit commit -qm "squash: add s"
echo later > "$L_PRIMARY/later.txt"; lgit add later.txt; lgit commit -qm later
# Detached at that same head: its change is on main, its commit is on nothing.
# A twin of the squashed commit that no ref contains, so the checkout is all that keeps it.
SQUASH_LOOSE="$(lgit commit-tree -p "$SQUASH_HEAD^" -m "add s, loose" "$SQUASH_HEAD^{tree}")"
lgit worktree add -q --detach "$L_ROOT/wt-squash-detached" "$SQUASH_LOOSE" 2>/dev/null
# The squashed commit itself: branch `squash` still contains it.
lgit worktree add -q --detach "$L_ROOT/wt-squash-detached-ref" "$SQUASH_HEAD" 2>/dev/null
# Detached at a commit that is itself on main.
lgit worktree add -q --detach "$L_ROOT/wt-ancestor-detached" "$(lgit rev-parse HEAD)" 2>/dev/null

# Landed by PR only: squash-merged, then reverted on main, so neither ancestry nor
# content can show it. A second branch at a different head has a PR record for a head
# that is not its own.
lgit worktree add -q "$L_ROOT/wt-pr" -b pr 2>/dev/null
echo p > "$L_ROOT/wt-pr/p.txt"
git -C "$L_ROOT/wt-pr" -c user.email=t@t -c user.name=t add p.txt
git -C "$L_ROOT/wt-pr" -c user.email=t@t -c user.name=t commit -qm "add p"
PR_HEAD="$(git -C "$L_ROOT/wt-pr" rev-parse HEAD)"
echo p > "$L_PRIMARY/p.txt"; lgit add p.txt; lgit commit -qm "squash: add p (#1)"
PR_MERGE="$(lgit rev-parse HEAD)"
lgit rm -q p.txt; lgit commit -qm "revert p"
lgit worktree add -q "$L_ROOT/wt-pr-other" -b pr-other 2>/dev/null
echo q > "$L_ROOT/wt-pr-other/q.txt"
git -C "$L_ROOT/wt-pr-other" -c user.email=t@t -c user.name=t add q.txt
git -C "$L_ROOT/wt-pr-other" -c user.email=t@t -c user.name=t commit -qm "add q"
lgit push -q origin main

# The PR proof names the repository from the configured URL, so the origin gets a GitHub
# identity and git reaches the local bare repository through insteadOf.
lgit config remote.origin.url https://github.com/acme/demo.git
lgit config "url.$L_ORIGIN.insteadOf" https://github.com/acme/demo.git

# The gh stub answers the question the janitor actually asks: which merged PRs, into this
# base, have THIS head. It filters on the commit in the endpoint path and requires the
# filter expression to carry the same head and base, so a janitor that stopped comparing
# the head SHA would stop matching here too.
cat > "$STUBS_IDLE/gh" <<'STUB'
#!/usr/bin/env bash
# Each record: <commit asked about> <that PR's head sha> <merge sha> <base>. The endpoint
# returns every PR associated with the commit; the stub then applies whichever conditions
# the caller's --jq filter actually states, so a filter that stops comparing the head or
# the base lets the wrong PR through here exactly as it would against GitHub.
[ -s "$GH_PULLS_FILE" ] || exit 1
host="" endpoint="" jq=""
while [ $# -gt 0 ]; do
  case "$1" in
    --hostname) host="$2"; shift 2 ;;
    --jq) jq="$2"; shift 2 ;;
    repos/*) endpoint="$1"; shift ;;
    *) shift ;;
  esac
done
[ "$host" = github.com ] || exit 1
sha="${endpoint#repos/acme/demo/commits/}"; sha="${sha%/pulls}"
while read -r asked head merge base; do
  [ "$asked" = "$sha" ] || continue
  case "$jq" in *'.head.sha == '*) case "$jq" in *".head.sha == \"$head\""*) ;; *) continue ;; esac ;; esac
  case "$jq" in *'.base.ref == '*) case "$jq" in *".base.ref == \"$base\""*) ;; *) continue ;; esac ;; esac
  # A filter that prints the base beside the merge leaves the base test to the caller.
  case "$jq" in *'(.base.ref)'*) echo "$base $merge" ;; *) echo "$merge" ;; esac
done < "$GH_PULLS_FILE"
STUB
chmod +x "$STUBS_IDLE/gh"
printf '%s %s %s main\n' "$PR_HEAD" "$PR_HEAD" "$PR_MERGE" > "$GH_PULLS_FILE"
# pr-other's commit is associated with a merged PR whose head later moved past it.
printf '%s %s %s main\n' "$(git -C "$L_ROOT/wt-pr-other" rev-parse HEAD)" \
  "2222222222222222222222222222222222222222" "$PR_MERGE" >> "$GH_PULLS_FILE"

OUT_L="$TMPDIR_ROOT/out-landed.txt"
_wj_idle --repo "$L_PRIMARY" > "$OUT_L"

expect_yes "unlanded work is KEEP(unlanded)" \
  file_after "$OUT_L" "wt-unlanded$" 2 "KEEP(unlanded)"
expect_yes "a squash-merged branch is landed by content" \
  file_after "$OUT_L" "wt-squash$" 2 "landed=content"
expect_yes "and is removable" \
  file_after "$OUT_L" "wt-squash$" 2 "REMOVABLE"
expect_yes "a detached HEAD whose change landed by content is KEEP(detached-head)" \
  file_after "$OUT_L" "wt-squash-detached$" 2 "KEEP(detached-head)"
expect_yes "the same, with a branch containing its commit, is removable" \
  file_after "$OUT_L" "wt-squash-detached-ref$" 2 "REMOVABLE"
expect_yes "a detached HEAD on the base is removable" \
  file_after "$OUT_L" "wt-ancestor-detached$" 2 "REMOVABLE"
expect_yes "a PR merged at this exact head lands work that was later reverted" \
  file_after "$OUT_L" "wt-pr$" 2 "landed=pr"
expect_yes "a PR recorded at a different head does not count" \
  file_after "$OUT_L" "wt-pr-other$" 2 "KEEP(unlanded)"

# launchd hands an agent PATH=/usr/bin:/bin:/usr/sbin:/sbin, where gh is not installed, so
# every scheduled sweep lost the merged-PR proof while session sweeps had it (0 against
# 54 landed=pr in one day's logs). An executed run appends the tool directories; the
# fixture's gh lives only in one of them.
LAUNCHD_PATH="/usr/bin:/bin:/usr/sbin:/sbin"
TOOL_GH="$TMPDIR_ROOT/tooldir-gh"
NO_GH="$TMPDIR_ROOT/stubs-no-gh"
mkdir -p "$TOOL_GH" "$NO_GH"
cp "$STUBS_IDLE/gh" "$TOOL_GH/gh"
for f in "$STUBS_IDLE"/*; do
  [ "$(basename "$f")" = gh ] || cp "$f" "$NO_GH/"
done
OUT_LP="$TMPDIR_ROOT/out-launchd-path.txt"
PATH="$NO_GH:$LAUNCHD_PATH" CC_WJ_TOOL_DIRS="$TOOL_GH" bash "$WJ" --repo "$L_PRIMARY" > "$OUT_LP" 2>&1 || true
expect_yes "under launchd's PATH, gh in a tool directory still proves landed=pr" \
  file_after "$OUT_LP" "wt-pr$" 2 "landed=pr"

OUT_NOGH="$TMPDIR_ROOT/out-no-gh.txt"
PATH="$NO_GH:$LAUNCHD_PATH" CC_WJ_TOOL_DIRS="" bash "$WJ" --repo "$L_PRIMARY" > "$OUT_NOGH" 2>&1 || true
expect_yes "with gh nowhere, the run says once that it cannot prove landing by PR" \
  test "$(grep -c "gh is not on PATH" "$OUT_NOGH")" -eq 1
expect_yes "and keeps what only a PR could prove landed" \
  file_after "$OUT_NOGH" "wt-pr$" 2 "KEEP(unlanded)"

expect_yes "sourcing the janitor leaves the caller's PATH unchanged" \
  env -i HOME="$HOME" PATH="$LAUNCHD_PATH" WJ="$WJ" /bin/bash -c \
    'source "$WJ" >/dev/null 2>&1; [ "$PATH" = "/usr/bin:/bin:/usr/sbin:/sbin" ]'

# The PR proof must not outlive the base: the merge commit has to be on what was fetched.
printf '%s %s %s main\n' "$PR_HEAD" "$PR_HEAD" "1111111111111111111111111111111111111111" > "$GH_PULLS_FILE"
OUT_L2="$TMPDIR_ROOT/out-landed2.txt"
# The fixture rewrites a merged PR's merge commit, which GitHub never does: no cache here.
CC_WJ_LANDED_CACHE=0 _wj_idle --repo "$L_PRIMARY" > "$OUT_L2"
expect_yes "a merged PR whose merge commit is not on the base does not count" \
  file_after "$OUT_L2" "wt-pr$" 2 "KEEP(unlanded)"
: > "$GH_PULLS_FILE"

# An origin that cannot be reached keeps everything, and says why once.
U_ROOT="$TMPDIR_ROOT/unfetched"
git clone -q "$L_ORIGIN" "$U_ROOT" 2>/dev/null
git -C "$U_ROOT" worktree add -q "$TMPDIR_ROOT/unfetched-wt" -b u origin/main 2>/dev/null
git -C "$U_ROOT" config remote.origin.url "$TMPDIR_ROOT/no-such-origin.git"
OUT_U="$TMPDIR_ROOT/out-unfetched.txt"
unfetched_rc=0
_wj_idle --repo "$U_ROOT" > "$OUT_U" || unfetched_rc=$?
expect_yes "an unreachable origin keeps its worktrees as KEEP(base-unfetched)" \
  file_after "$OUT_U" "unfetched-wt$" 2 "KEEP(base-unfetched)"
expect_yes "and the report says the base could not be fetched" \
  file_has "$OUT_U" "could not be fetched"
expect_yes "and it carries git's own reason" \
  file_has "$OUT_U" "could not be fetched (rc=[0-9]*): .*no-such-origin"
# Credentials an origin URL carries never reach the report.
git -C "$U_ROOT" config remote.origin.url "http://user:s3cr3t-token@127.0.0.1:9/x.git"
OUT_UC="$TMPDIR_ROOT/out-unfetched-cred.txt"
_wj_idle --repo "$U_ROOT" > "$OUT_UC" 2>&1 || true
expect_yes "a failed fetch over a credentialed URL still says why" \
  file_has "$OUT_UC" "could not be fetched (rc=[0-9]*): .*127.0.0.1"
expect_no "and blanks the credential" \
  file_has "$OUT_UC" "s3cr3t-token"
git -C "$U_ROOT" config remote.origin.url "$TMPDIR_ROOT/no-such-origin.git"
expect_yes "and the incomplete repository makes the run fail observably" \
  test "$unfetched_rc" -ne 0


# ─── What git itself protects ─────────────────────────────────────────────────
#
# Found by running the report on a real repository: Claude Code locks the worktrees it
# creates for agents (`claude agent <id> (pid ...)`), and one such worktree - landed,
# clean, idle - was classified REMOVABLE. A lock is an explicit request to keep.

lgit worktree add -q "$L_ROOT/wt-locked" -b locked-wt origin/main 2>/dev/null
lgit worktree lock --reason "claude agent agent-test (pid 1)" "$L_ROOT/wt-locked"

# A populated submodule carries state the outer status does not show.
SUB_SRC="$L_ROOT/sub-src"
git init -q "$SUB_SRC" -b main
git -C "$SUB_SRC" -c user.email=t@t -c user.name=t commit -q --allow-empty -m sub
lgit worktree add -q "$L_ROOT/wt-submodule" -b submodule-wt origin/main 2>/dev/null
git -C "$L_ROOT/wt-submodule" -c protocol.file.allow=always -c user.email=t@t -c user.name=t \
  submodule add -q "$SUB_SRC" sub >/dev/null 2>&1
git -C "$L_ROOT/wt-submodule" -c user.email=t@t -c user.name=t commit -qm "add submodule"
git -C "$L_ROOT/wt-submodule" push -q origin HEAD:main 2>/dev/null

OUT_GITKEEP="$TMPDIR_ROOT/out-gitkeep.txt"
_wj_idle --repo "$L_PRIMARY" > "$OUT_GITKEEP"

expect_yes "the submodule fixture is landed, so only the submodule can keep it" \
  file_after "$OUT_GITKEEP" "wt-submodule$" 1 "landed=ancestor"
expect_yes "a locked worktree is KEEP(locked)" \
  file_after "$OUT_GITKEEP" "wt-locked$" 2 "KEEP(locked)"
expect_yes "and the report carries the lock's reason" \
  file_after "$OUT_GITKEEP" "wt-locked$" 3 "claude agent agent-test"
expect_yes "a worktree with a populated submodule is KEEP(submodule)" \
  file_after "$OUT_GITKEEP" "wt-submodule$" 2 "KEEP(submodule)"

# ─── A repository declares its own byproducts, on its base ───────────────────

C_ROOT="$TMPDIR_ROOT/contents"
mkdir -p "$C_ROOT"
C_ORIGIN="$C_ROOT/origin.git"
C_PRIMARY="$C_ROOT/primary"
git init -q --bare "$C_ORIGIN" -b main
git clone -q "$C_ORIGIN" "$C_PRIMARY" 2>/dev/null
cgit() { git -C "$C_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
printf 'logs/\nnotes.txt\nbuild/\nnode_modules/\n' > "$C_PRIMARY/.gitignore"
printf '# runtime output\nlogs/*.log   # the API opens this on import\n/build/\n*\n[[:alpha:]][[:alpha:]]*\n' \
  > "$C_PRIMARY/.worktree-regenerable"
echo x > "$C_PRIMARY/README"
cgit add -A; cgit commit -qm base; cgit push -q origin main

c_wt() { cgit worktree add -q "$C_ROOT/$1" -b "$1" origin/main 2>/dev/null; echo "$C_ROOT/$1"; }
W_LOGS=$(c_wt wt-logs);     mkdir -p "$W_LOGS/logs"; : > "$W_LOGS/logs/api.log"
W_NOTES=$(c_wt wt-notes);   echo "remember" > "$W_NOTES/notes.txt"
W_CRED=$(c_wt wt-cred);     mkdir -p "$W_CRED/build/out"; echo SECRET=1 > "$W_CRED/build/out/.env"
W_NM=$(c_wt wt-nm-cred);    mkdir -p "$W_NM/node_modules/pkg"; echo k > "$W_NM/node_modules/pkg/deploy.pem"
W_MIXED=$(c_wt wt-mixed);   mkdir -p "$W_MIXED/logs"; : > "$W_MIXED/logs/api.log"; echo n > "$W_MIXED/logs/notes.md"
# A branch that declares its own ignored file disposable. The declaration is on the
# branch, not on the base, and must discount nothing.
W_SELF=$(c_wt wt-selfdecl)
printf 'notes.txt\n' >> "$W_SELF/.worktree-regenerable"
git -C "$W_SELF" -c user.email=t@t -c user.name=t commit -qam "declare my notes disposable"
echo "remember" > "$W_SELF/notes.txt"

OUT_C="$TMPDIR_ROOT/out-contents.txt"
_wj_idle --repo "$C_PRIMARY" > "$OUT_C"

expect_yes "a declared log inside a collapsed ignored directory is discounted" \
  file_after "$OUT_C" "wt-logs$" 2 "REMOVABLE"
expect_yes "an undeclared ignored file keeps the worktree" \
  file_after "$OUT_C" "wt-notes$" 2 "KEEP(unrebuildable=1)"
expect_yes "and the report names it" \
  file_after "$OUT_C" "wt-notes$" 3 "kept by: !! notes.txt"
expect_yes "and says where a declaration would release it" \
  file_after "$OUT_C" "wt-notes$" 4 "list it in .worktree-regenerable on origin/main"
expect_yes "a declared directory holding a credential keeps the worktree" \
  file_after "$OUT_C" "wt-cred$" 3 "declared, but holds a credential-shaped file"
expect_yes "a cache holding a credential two levels down keeps the worktree" \
  file_after "$OUT_C" "wt-nm-cred$" 3 "node_modules/ (holds a credential-shaped file)"
expect_yes "a collapsed directory with one undeclared file keeps the worktree" \
  file_after "$OUT_C" "wt-mixed$" 2 "KEEP(unrebuildable=1)"
expect_yes "a declaration only on the branch discounts nothing" \
  file_after "$OUT_C" "wt-selfdecl$" 3 "kept by: !! notes.txt"
expect_yes "a pattern that names no path is dropped, and said so" \
  file_has "$OUT_C" "name no path: \\*"

# A name git would C-quote without -z. Read raw, it is matched as the file it is.
W_UTF=$(c_wt wt-utf8)
# A tracked file beside the cache, or git collapses the whole directory to `!! café/`.
mkdir -p "$W_UTF/café/node_modules"; echo 1 > "$W_UTF/café/node_modules/i.js"
echo src > "$W_UTF/café/src.txt"
git -C "$W_UTF" -c user.email=t@t -c user.name=t add "café/src.txt"
git -C "$W_UTF" -c user.email=t@t -c user.name=t commit -qm "tracked beside the cache"
git -C "$W_UTF" -c user.email=t@t -c user.name=t -c core.quotepath=true status --porcelain --ignored > "$TMPDIR_ROOT/utf8-status.txt"
expect_yes "the non-ASCII fixture is one git quotes without -z" \
  file_has "$TMPDIR_ROOT/utf8-status.txt" '"caf'
expect_yes "a cache under a non-ASCII directory is still discounted" \
  undiscounted_is "$W_UTF" 0

# ─── Build output beside its builder needs no declaration (stima-api#7106) ───

B_ROOT="$TMPDIR_ROOT/build-output"
mkdir -p "$B_ROOT"
B_ORIGIN="$B_ROOT/origin.git"
B_PRIMARY="$B_ROOT/primary"
git init -q --bare "$B_ORIGIN" -b main
git clone -q "$B_ORIGIN" "$B_PRIMARY" 2>/dev/null
bgit() { git -C "$B_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
mkdir -p "$B_PRIMARY/web" "$B_PRIMARY/py" "$B_PRIMARY/gosvc" "$B_PRIMARY/plain"
echo '{}' > "$B_PRIMARY/web/package.json"
echo '[project]' > "$B_PRIMARY/py/pyproject.toml"
echo 'module x' > "$B_PRIMARY/gosvc/go.mod"
echo x > "$B_PRIMARY/plain/README"
# No .worktree-regenerable at all: what is discounted here is discounted by the rule alone.
printf 'dist/\nbuild/\n__pycache__/\n/gosvc/app\n/gosvc/bin/\n' > "$B_PRIMARY/.gitignore"
bgit add -A; bgit commit -qm base; bgit push -q origin main
b_wt() { bgit worktree add -q "$B_ROOT/$1" -b "$1" origin/main 2>/dev/null; echo "$B_ROOT/$1"; }
# A new rule: spot-checked by default (review P3-4), so the cases below decide with it on.
export CC_WJ_NEW_RULES_MODE=auto

W=$(b_wt wt-dist); mkdir -p "$W/web/dist"; echo 1 > "$W/web/dist/app.js"
expect_yes "an ignored dist/ beside a package.json is discounted" undiscounted_is "$W" 0
W=$(b_wt wt-dist-bare); mkdir -p "$W/plain/dist"; echo 1 > "$W/plain/dist/app.js"
expect_yes "an ignored dist/ with no builder beside it keeps the worktree" undiscounted_is "$W" 1
W=$(b_wt wt-pybuild); mkdir -p "$W/py/build/lib"; echo 1 > "$W/py/build/lib/m.py"
expect_yes "an ignored build/ beside a pyproject.toml is discounted" undiscounted_is "$W" 0
W=$(b_wt wt-pyc); mkdir -p "$W/py/__pycache__"; echo 1 > "$W/py/__pycache__/m.cpython-312.pyc"
expect_yes "an ignored __pycache__/ is discounted" undiscounted_is "$W" 0
W=$(b_wt wt-distcred); mkdir -p "$W/web/dist/out"; echo SECRET=1 > "$W/web/dist/out/.env"
expect_yes "build output holding a credential keeps the worktree" undiscounted_is "$W" 1
pins_name() { _cc_wj_pins "$1" | grep -qF "$2"; }
expect_yes "  and says why" pins_name "$W" "web/dist/ (build output, but holds a credential-shaped file)"
W=$(b_wt wt-gobin); cp /bin/ls "$W/gosvc/app"
expect_yes "an ignored executable beside a go.mod is discounted" undiscounted_is "$W" 0
W=$(b_wt wt-gotext); echo 'not a binary' > "$W/gosvc/app"
expect_yes "an ignored non-executable beside a go.mod keeps the worktree" undiscounted_is "$W" 1
W=$(b_wt wt-gobindir); mkdir -p "$W/gosvc/bin"; cp /bin/ls "$W/gosvc/bin/a"; cp /bin/ls "$W/gosvc/bin/b"
expect_yes "an ignored bin/ of executables beside a go.mod is discounted" undiscounted_is "$W" 0
W=$(b_wt wt-gobinmixed); mkdir -p "$W/gosvc/bin"; cp /bin/ls "$W/gosvc/bin/a"; echo n > "$W/gosvc/bin/notes.txt"
expect_yes "an ignored bin/ holding anything but executables keeps the worktree" undiscounted_is "$W" 1
W=$(b_wt wt-gobinsub); mkdir -p "$W/gosvc/bin/sub"; cp /bin/ls "$W/gosvc/bin/sub/a"
expect_yes "an ignored bin/ holding a directory keeps the worktree" undiscounted_is "$W" 1
unset CC_WJ_NEW_RULES_MODE
W="$B_ROOT/wt-dist"
expect_yes "spotcheck (the default): build output still keeps the worktree" undiscounted_is "$W" 1
newrule_logged() {
  local log="$TMPDIR_ROOT/newrule-$2"; : > "$log"
  _CC_WJ_NEWRULE_LOG="$log" _cc_wj_pins "$1" >/dev/null
  grep -qxF "$1"$'\t'"build-output"$'\t'"$3" "$log"
}
expect_yes "  and the inventory is told the rule that would discount it" newrule_logged "$W" dist "web/dist/"
expect_yes "spotcheck: an executable beside a go.mod keeps it too" undiscounted_is "$B_ROOT/wt-gobin" 1
expect_yes "  and is logged by the same rule" newrule_logged "$B_ROOT/wt-gobin" gobin "gosvc/app"

# ─── Bounded commands ─────────────────────────────────────────────────────────

timeout_rc_is_124() {
  local rc=0
  _cc_wj_with_timeout 1 sleep 30 || rc=$?
  [ "$rc" -eq 124 ]
}
expect_yes "a command past its bound returns 124" timeout_rc_is_124

# The bound ends the group, not just the child: a grandchild holding the output pipe
# would otherwise keep `$(...)` waiting.
timeout_ends_the_group() {
  local marker="$TMPDIR_ROOT/grandchild.pid" start end
  start=$(date +%s)
  _cc_wj_with_timeout 1 bash -c 'sleep 30 & echo $! > "$1"; wait' _ "$marker" >/dev/null 2>&1
  end=$(date +%s)
  sleep 1
  [ $((end - start)) -lt 10 ] && ! ps -p "$(cat "$marker")" >/dev/null 2>&1
}
expect_yes "a bounded command's grandchild is ended with it" timeout_ends_the_group

# And when the command exits on its own: a background grandchild it leaves holding the
# output pipe would keep a `$(...)` caller waiting for as long as the grandchild lives.
exit_ends_the_group() {
  local marker="$TMPDIR_ROOT/leftover.pid" start end
  start=$(date +%s)
  out="$(_cc_wj_with_timeout 20 bash -c 'sleep 30 & echo $! > "$1"; exit 0' _ "$marker")"
  end=$(date +%s)
  [ $((end - start)) -lt 10 ] && ! ps -p "$(cat "$marker")" >/dev/null 2>&1
}
expect_yes "a command that exits leaves no grandchild holding its output" exit_ends_the_group

timeout_passes_status() {
  local rc=0
  _cc_wj_with_timeout 5 bash -c 'exit 3' || rc=$?
  [ "$rc" -eq 3 ]
}
expect_yes "a command inside its bound keeps its own exit status" timeout_passes_status

# A worktree can sit on a stalled filesystem or contain a pathological ignored tree.
# One unreadable status must conservatively pin that worktree without holding the whole
# scheduled sweep forever.
STATUS_STUBS="$TMPDIR_ROOT/stubs-status-timeout"
mkdir -p "$STATUS_STUBS"
REAL_GIT=$(command -v git)
cat > "$STATUS_STUBS/git" <<STUB
#!/usr/bin/env bash
case " \$* " in
  *" status "*) sleep 3 ;;
esac
exec "$REAL_GIT" "\$@"
STUB
chmod +x "$STATUS_STUBS/git"

git_status_scan_is_bounded() {
  local start end out
  start=$(date +%s)
  out="$(PATH="$STATUS_STUBS:$PATH" CC_WJ_GIT_STATUS_TIMEOUT_SECONDS=1 _cc_wj_pins "$R_CACHE")"
  end=$(date +%s)
  [ $((end - start)) -lt 3 ] && [ "$out" = "?? (git status timed out after 1s)" ]
}
expect_yes "a timed-out git status pins the worktree and lets the sweep continue" \
  git_status_scan_is_bounded

# ─── Session mode ─────────────────────────────────────────────────────────────

S_ROOT="$TMPDIR_ROOT/session"
mkdir -p "$S_ROOT"
S_ORIGIN="$S_ROOT/origin.git"
S_PRIMARY="$S_ROOT/primary"
git init -q --bare "$S_ORIGIN" -b main
git clone -q "$S_ORIGIN" "$S_PRIMARY" 2>/dev/null
sgit() { git -C "$S_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$S_PRIMARY/README"; sgit add README; sgit commit -qm base; sgit push -q origin main
sgit worktree add -q "$S_ROOT/wt-done" -b done origin/main 2>/dev/null
sgit worktree add -q "$S_ROOT/wt-mine" -b mine origin/main 2>/dev/null
S_LOG="$TMPDIR_ROOT/session.log"

# Polls the log for the end marker rather than sleeping a fixed time: the sweep is
# detached, and a fixed sleep either wastes time or reads a half-written log.
wait_session_end() {
  local want="$1" i=0
  while [ "$i" -lt 60 ]; do
    [ "$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)" -ge "$want" ] && return 0
    sleep 0.5
    i=$((i + 1))
  done
  return 1
}

# A slow process scan, so the launcher can be shown to return before the sweep ends.
SLOW_STUBS="$TMPDIR_ROOT/stubs-slow"
mkdir -p "$SLOW_STUBS"
cat > "$SLOW_STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
sleep 3
case " $* " in
  *" -d cwd "*) cat "$LSOF_CWD_FILE" ;;
  *) cat "$LSOF_OPEN_FILE" ;;
esac
STUB
chmod +x "$SLOW_STUBS/lsof"

session_returns_first() {
  local start end
  start=$(date +%s)
  CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_ROOT/wt-mine" \
    PATH="$SLOW_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --session </dev/null
  end=$(date +%s)
  [ $((end - start)) -lt 3 ]
}
expect_yes "--session returns before the sweep finishes" session_returns_first

# While the slow scan runs, the sweep is its own session and process group leader.
session_is_detached() {
  local pid="" i=0
  while [ -z "$pid" ] && [ "$i" -lt 20 ]; do
    pid="$(sed -n 's/.*(pid \([0-9][0-9]*\))$/\1/p' "$S_LOG" 2>/dev/null | tail -n 1)"
    [ -n "$pid" ] || sleep 0.2
    i=$((i + 1))
  done
  [ -n "$pid" ] || return 1
  [ "$(ps -o pgid= -p "$pid" | tr -d ' ')" = "$pid" ] &&
    [ "$(ps -o pgid= -p "$pid" | tr -d ' ')" != "$(ps -o pgid= -p $$ | tr -d ' ')" ]
}
expect_yes "the session sweep leads its own process group" session_is_detached
expect_yes "the session sweep finishes and records its end" wait_session_end 1
expect_yes "the run record carries start time, elapsed seconds and free space" \
  bash -c 'grep -q "session sweep 20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]T" "$1" &&
           grep -q "elapsed=[0-9]*s free_before=[0-9.]*GiB free_after=[0-9.]*GiB" "$1"' _ "$S_LOG"
expect_yes "without opt-in the session sweep only reports" \
  bash -c 'grep -q "dry-run" "$1" && [ -d "$2" ]' _ "$S_LOG" "$S_ROOT/wt-done"

CC_WJ_SESSION_APPLY=yes CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_ROOT/wt-mine" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session </dev/null
wait_session_end 2
expect_yes "a truthy-looking value is not consent" \
  bash -c 'grep -q "CC_WJ_SESSION_APPLY=yes is not 1; reporting only" "$1" && [ -d "$2" ]' \
    _ "$S_LOG" "$S_ROOT/wt-done"

printf '{"session_id":"x","cwd":"%s"}\n' "$S_ROOT/wt-mine" |
  CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_ROOT/wt-mine" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
wait_session_end 3
expect_no "with CC_WJ_SESSION_APPLY=1 a landed idle worktree is removed" \
  test -d "$S_ROOT/wt-done"
expect_yes "the session's own checkout is kept" \
  bash -c 'grep -q "KEEP(this-session)" "$1" && [ -d "$2" ]' _ "$S_LOG" "$S_ROOT/wt-mine"

S_OUTSIDE="$TMPDIR_ROOT/not-a-repo"
mkdir -p "$S_OUTSIDE"
CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_OUTSIDE" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session </dev/null
wait_session_end 4
expect_yes "a session outside any repository sweeps nothing and says so" \
  file_has "$S_LOG" "is not inside a git repository; swept nothing"

# ─── The sweep lock ───────────────────────────────────────────────────────────

sgit worktree add -q "$S_ROOT/wt-locked" -b locked origin/main 2>/dev/null
S_LOCK="$(git -C "$S_PRIMARY" rev-parse --path-format=absolute --git-common-dir)/cc-reaper-worktree-janitor.lock"
# A live holder that is this script by name.
bash -c 'exec -a worktree-janitor-holder sleep 30' &
HOLDER=$!
sleep 0.3
mkdir -p "$S_LOCK"; echo "$HOLDER" > "$S_LOCK/pid"; ps -o command= -p "$HOLDER" > "$S_LOCK/cmd"
OUT_LOCK="$TMPDIR_ROOT/out-lock.txt"
LOCK_RC=0
PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" --apply > "$OUT_LOCK" 2>&1 || LOCK_RC=$?
# A live holder is another removal or trim sweep of this repository: deferring to it is not
# a failure, and reporting one buried the real ones.
expect_yes "a run that deferred to a live sweep exits 0" test "$LOCK_RC" -eq 0
expect_yes "a live sweep's lock blocks removal, and the run says it deferred" \
  bash -c 'grep -q "another worktree-janitor sweep (pid [0-9]*) holds .*; deferred to it" "$1" && [ -d "$2" ]' \
    _ "$OUT_LOCK" "$S_ROOT/wt-locked"
# A live pid that no longer runs the command recorded with it is not a sweep.
echo "bash /somewhere/worktree-janitor.sh --apply" > "$S_LOCK/cmd"
OUT_LOCK_REUSED="$TMPDIR_ROOT/out-lock-reused.txt"
_wj_idle --repo "$S_PRIMARY" > /dev/null
PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" --apply > "$OUT_LOCK_REUSED" 2>&1
expect_no "a live pid recorded with another command does not hold the lock" \
  test -d "$S_ROOT/wt-locked"
sgit worktree add -q "$S_ROOT/wt-locked" -b locked2 origin/main 2>/dev/null
mkdir -p "$S_LOCK"; echo "$HOLDER" > "$S_LOCK/pid"; ps -o command= -p "$HOLDER" > "$S_LOCK/cmd"
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null
OUT_LOCK2="$TMPDIR_ROOT/out-lock2.txt"
_wj_idle --repo "$S_PRIMARY" --apply > "$OUT_LOCK2"
expect_no "a dead holder's lock is taken over" \
  test -d "$S_ROOT/wt-locked"
expect_no "and released afterwards" \
  test -d "$S_LOCK"

# A stale regular file where the lock directory belongs has no holder to defer to (stima-api#7895,
# a heartbeat touch left a 0-byte one and every sweep of the repository then failed). It is
# removed and the lock taken, so the sweep runs. A lock that truly cannot be taken is still a
# failure: the case after this one, and the lock-ro / no-such-dir cases below.
sgit worktree add -q "$S_ROOT/wt-locked" -b locked3 origin/main 2>/dev/null
: > "$S_LOCK"
touch -t "$(date -v-5M +%Y%m%d%H%M)" "$S_LOCK"
OUT_LOCK3="$TMPDIR_ROOT/out-lock3.txt"
LOCK3_RC=0
PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" --apply > "$OUT_LOCK3" 2>&1 || LOCK3_RC=$?
expect_yes "a stale file at the lock path is removed and the sweep runs, exiting 0" test "$LOCK3_RC" -eq 0
expect_yes "and says so, without a could-not-be-taken line, and the lock is released" \
  bash -c 'grep -qF "the sweep lock $3 was a file, not a lock directory; removed it and took the lock" "$1" && ! grep -q "could not be taken" "$1" && [ ! -e "$3" ] && [ ! -d "$2" ]' \
    _ "$OUT_LOCK3" "$S_ROOT/wt-locked" "$S_LOCK"
rm -f "$S_LOCK"
_wj_idle --repo "$S_PRIMARY" --apply > /dev/null

# A lock that truly cannot be taken is still a failure for the whole sweep: a stale directory
# with no pid and something else inside is not a live holder, rmdir cannot clear it and mkdir
# cannot replace it. The sweep exits non-zero and removes nothing.
sgit worktree add -q "$S_ROOT/wt-locked4" -b locked4 origin/main 2>/dev/null
mkdir "$S_LOCK"; : > "$S_LOCK/stray"
touch -t "$(date -v-5M +%Y%m%d%H%M)" "$S_LOCK"
OUT_LOCK4="$TMPDIR_ROOT/out-lock4.txt"
LOCK4_RC=0
PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" --apply > "$OUT_LOCK4" 2>&1 || LOCK4_RC=$?
expect_yes "a lock that cannot be taken still exits non-zero" test "$LOCK4_RC" -ne 0
expect_yes "and removes nothing" \
  bash -c 'grep -q "could not be taken; removed nothing" "$1" && [ -d "$2" ]' \
    _ "$OUT_LOCK4" "$S_ROOT/wt-locked4"
rm -f "$S_LOCK/stray"; rmdir "$S_LOCK"
_wj_idle --repo "$S_PRIMARY" --apply > /dev/null

# mkdir can also fail with nothing there to defer to: a missing or unwritable parent, as
# when the git common dir cannot be resolved and the lock lands at `/`. That must not read
# as a sweep caught between its mkdir and its writes.
LOCK_RO="$TMPDIR_ROOT/lock-ro"
mkdir -p "$LOCK_RO"; chmod 555 "$LOCK_RO"
for unlockable in "$TMPDIR_ROOT/no-such-dir/x.lock" "$LOCK_RO/x.lock"; do
  expect_yes "a lock whose parent is missing or unwritable is a failure, not a deferral ($(basename "$(dirname "$unlockable")"))" \
    bash -c 'source "$1" >/dev/null 2>&1; _cc_wj_lock "$2" > /dev/null; [ "$?" -eq 1 ]' _ "$WJ" "$unlockable"
done
chmod 755 "$LOCK_RO"


# ─── The decision is asked again right before removal ────────────────────────
#
# A sweep over many worktrees decides from scans taken before its loop began. A session
# that enters a worktree after that scan must still keep it. The stub reports nobody on
# its first open-file listing and a holder on every later one.

sgit worktree add -q "$S_ROOT/wt-entered" -b entered origin/main 2>/dev/null
RACE_STUBS="$TMPDIR_ROOT/stubs-race"
mkdir -p "$RACE_STUBS"
RACE_COUNT="$TMPDIR_ROOT/race-count"
: > "$RACE_COUNT"
export RACE_COUNT RACE_WT="$(phys "$S_ROOT/wt-entered")"
cat > "$RACE_STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *)
    echo x >> "$RACE_COUNT"
    if [ "$(wc -l < "$RACE_COUNT")" -le 1 ]; then
      printf 'p1\nn/dev/null\n'
    else
      printf 'p1\nn/dev/null\np4242\nn%s/editor.swp\n' "$RACE_WT"
    fi ;;
esac
STUB
chmod +x "$RACE_STUBS/lsof"
OUT_RACE="$TMPDIR_ROOT/out-race.txt"
PATH="$RACE_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" --apply > "$OUT_RACE" 2>&1
expect_yes "a holder that appears after the scan keeps the worktree" \
  bash -c 'grep -q "entered or changed between the scan and the removal" "$1" && [ -d "$2" ]' \
    _ "$OUT_RACE" "$S_ROOT/wt-entered"


# ─── Review round 2: what the first candidate could not see ───────────────────

R2_ROOT="$TMPDIR_ROOT/r2"
mkdir -p "$R2_ROOT"
R2_ORIGIN="$R2_ROOT/origin.git"
R2_PRIMARY="$R2_ROOT/primary"
git init -q --bare "$R2_ORIGIN" -b main
git clone -q "$R2_ORIGIN" "$R2_PRIMARY" 2>/dev/null
r2git() { git -C "$R2_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$R2_PRIMARY/README"; r2git add README; r2git commit -qm base
echo y > "$R2_PRIMARY/second"; r2git add second; r2git commit -qm second; r2git push -q origin main
R2_FIRST="$(r2git rev-parse HEAD~1)"
r2_wt() { r2git worktree add -q "$1" -b "$2" origin/main 2>/dev/null; }

# Old, as far as every mtime the idle gate reads is concerned: the tree and the
# worktree's git administrative files.
age_tree() {
  local gd
  find -H "$1" -exec touch -h -t 202001010000 {} + 2>/dev/null
  gd="$(git -C "$1" rev-parse --absolute-git-dir)"
  find "$gd" -exec touch -h -t 202001010000 {} + 2>/dev/null
}

# An lsof stub that spells names the way lsof can in any locale: every byte outside
# printable ASCII escaped as \xNN, and a backslash doubled. Real lsof escapes U+200B,
# U+200F, U+FEFF and U+0085 even under en_US.UTF-8, so no locale yields raw names.
ESC_STUBS="$TMPDIR_ROOT/stubs-escape"
mkdir -p "$ESC_STUBS"
cat > "$ESC_STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in *" -d cwd "*) f="$LSOF_CWD_FILE" ;; *) f="$LSOF_OPEN_FILE" ;; esac
[ -n "${LSOF_LOCALE_LOG:-}" ] && printf '%s\n' "${LC_ALL-unset}" >> "$LSOF_LOCALE_LOG"
perl -pe 's/\\/\\\\/g; s/([^\x20-\x7e\n])/sprintf("\\x%02x", ord $1)/ge' "$f"
STUB
chmod +x "$ESC_STUBS/lsof"

r2_wt "$R2_ROOT/專案-wt" cjk
r2_wt "$R2_ROOT/back\\slash-wt" backslash
r2_wt "$R2_ROOT/閒置-wt" cjk-idle
ZW="$(printf 'zw\342\200\213x-wt')"
r2_wt "$R2_ROOT/$ZW" zero-width
printf 'p1\nn/\np55\nn%s\np56\nn%s\np57\nn%s/editor.swp\n' "$(phys "$R2_ROOT/專案-wt")" \
  "$(phys "$R2_ROOT/back\\slash-wt")" "$(phys "$R2_ROOT/$ZW")" > "$LSOF_CWD_FILE"
OUT_ESC="$TMPDIR_ROOT/out-escape.txt"
LSOF_LOCALE_LOG="$TMPDIR_ROOT/lsof-locale.log"
LSOF_LOCALE_LOG="$LSOF_LOCALE_LOG" LC_ALL=en_US.UTF-8 PATH="$ESC_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$R2_PRIMARY" > "$OUT_ESC" 2>&1
# In a double-byte locale such as ja_JP.SJIS lsof leaves `\` undoubled after a lead byte,
# and the decoded name no longer matches. Found in review round 3.
expect_yes "both holder scans run in the C locale whatever the caller's" \
  bash -c '[ "$(sort -u "$1")" = C ] && [ "$(wc -l < "$1" | tr -d " ")" = 2 ]' _ "$LSOF_LOCALE_LOG"
lsof_default

# Found by review: lsof escapes these bytes, so a match against git's raw spelling of the
# path finds no holder. The realistic locale for a hook or launchd is C.
expect_yes "a held worktree with a non-ASCII path is kept" \
  file_after "$OUT_ESC" "專案-wt$" 2 "KEEP(active-session)"
expect_yes "a held worktree whose path holds a backslash is kept" \
  file_after "$OUT_ESC" 'back\\slash-wt$' 2 "KEEP(active-session)"
# The other direction: scanned in a UTF-8 locale, a non-ASCII path nobody holds is
# matched as the name it is, and is not kept merely for being non-ASCII.
expect_yes "an unheld worktree with a non-ASCII path is still removable" \
  file_after "$OUT_ESC" "閒置-wt$" 2 "REMOVABLE"

# Found in review round 2: under a UTF-8 locale real lsof still escapes a zero-width
# space, so a holder of this worktree matched nothing whatever locale the scan ran in.
expect_yes "a held worktree whose path holds an invisible character is kept" \
  bash -c 'grep -a -A 2 -- "zw.*x-wt$" "$1" | grep -q "KEEP(active-session)"' _ "$OUT_ESC"

# A tab in the path would shift every field of the inventory line that carries it.
r2_wt "$R2_ROOT/tab	wt" tabwt
OUT_TAB="$TMPDIR_ROOT/out-tab.txt"
_wj_idle --repo "$R2_PRIMARY" > "$OUT_TAB"
expect_yes "a worktree whose path holds a tab is KEEP(unsafe-path)" \
  file_after "$OUT_TAB" "tab?wt$" 2 "KEEP(unsafe-path)"
OUT_TAB_APPLY="$TMPDIR_ROOT/out-tab-apply.txt"
_wj_idle --repo "$R2_PRIMARY" --apply > "$OUT_TAB_APPLY"
expect_yes "and is never removed" test -d "$R2_ROOT/tab	wt"

# ─── Idle, measured where the work actually happens ──────────────────────────

IDLE_ROOT="$TMPDIR_ROOT/idle"
mkdir -p "$IDLE_ROOT"
IDLE_ORIGIN="$IDLE_ROOT/origin.git"
IDLE_PRIMARY="$IDLE_ROOT/primary"
git init -q --bare "$IDLE_ORIGIN" -b main
git clone -q "$IDLE_ORIGIN" "$IDLE_PRIMARY" 2>/dev/null
igit() { git -C "$IDLE_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$IDLE_PRIMARY/README"; igit add README; igit commit -qm base
echo y > "$IDLE_PRIMARY/second"; igit add second; igit commit -qm second; igit push -q origin main
I_FIRST="$(igit rev-parse HEAD~1)"

# Pressure trim fixture: the branch is intentionally unlanded. Trimming removes only
# ignored package/build trees after holder and harness-claim gates pass; the worktree
# and branch remain available for a later resume.
igit worktree add -q "$IDLE_ROOT/wt-trim" -b trim-regenerable origin/main 2>/dev/null
TRIM_WT="$IDLE_ROOT/wt-trim"
printf 'node_modules/\n.next/\n' > "$TRIM_WT/.gitignore"
igit -C "$TRIM_WT" add .gitignore
igit -C "$TRIM_WT" commit -qm "declare trim fixture caches"
mkdir -p "$TRIM_WT/node_modules/pkg" "$TRIM_WT/.next/cache"
printf 'package\n' > "$TRIM_WT/node_modules/pkg/index.js"
printf 'next\n' > "$TRIM_WT/.next/cache/data"
TRIM_WT_PHYS="$(phys "$TRIM_WT")"

OUT_TRIM="$TMPDIR_ROOT/out-trim.txt"
_wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable > "$OUT_TRIM"
expect_yes "trim dry-run names node_modules as a candidate" \
  file_has "$OUT_TRIM" "TRIM_CANDIDATE  $TRIM_WT_PHYS/node_modules"
expect_yes "trim dry-run names .next as a candidate" \
  file_has "$OUT_TRIM" "TRIM_CANDIDATE  $TRIM_WT_PHYS/.next"
expect_yes "trim dry-run does not delete the worktree" \
  test -d "$TRIM_WT"

# A holder appears before the apply pass. The safety boundary must keep the entire
# worktree untouched, including both regenerable directories.
printf 'p1\nn/\np12345\nn%s\n' "$(phys "$TRIM_WT")" > "$LSOF_CWD_FILE"
OUT_TRIM_HELD="$TMPDIR_ROOT/out-trim-held.txt"
_wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_TRIM_HELD"
expect_yes "trim apply keeps a worktree with an active holder" \
  file_has "$OUT_TRIM_HELD" "KEEP(active-session)"
expect_yes "trim active holder leaves node_modules intact" \
  test -d "$TRIM_WT/node_modules"
expect_yes "trim active holder leaves .next intact" \
  test -d "$TRIM_WT/.next"
lsof_default

OUT_TRIM_APPLY="$TMPDIR_ROOT/out-trim-apply.txt"
_wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_TRIM_APPLY"
expect_yes "trim apply reports reclaimed directories" \
  file_has "$OUT_TRIM_APPLY" "trimmed=2"
expect_yes "trim apply keeps the worktree" \
  test -d "$TRIM_WT"
expect_yes "trim apply keeps the branch" \
  git -C "$IDLE_PRIMARY" show-ref --verify --quiet refs/heads/trim-regenerable
expect_no "trim apply removes node_modules only" \
  test -e "$TRIM_WT/node_modules"
expect_no "trim apply removes .next only" \
  test -e "$TRIM_WT/.next"
expect_yes "trim apply leaves authored .gitignore" \
  test -f "$TRIM_WT/.gitignore"

# A dirty tree: its uncommitted file is never a candidate, so only the idle window
# decides. Fresh, it keeps everything; untouched past the window, only the caches go.
igit worktree add -q "$IDLE_ROOT/wt-trim-dirty" -b trim-dirty origin/main 2>/dev/null
DIRTY_WT="$IDLE_ROOT/wt-trim-dirty"
printf 'node_modules/\n' > "$DIRTY_WT/.gitignore"
igit -C "$DIRTY_WT" add .gitignore
igit -C "$DIRTY_WT" commit -qm "declare dirty fixture caches"
mkdir -p "$DIRTY_WT/node_modules/pkg"
printf 'package\n' > "$DIRTY_WT/node_modules/pkg/index.js"
printf 'work in progress\n' > "$DIRTY_WT/draft.txt"
echo edited >> "$DIRTY_WT/README"
OUT_DIRTY_FRESH="$TMPDIR_ROOT/out-trim-dirty-fresh.txt"
CC_WJ_TRIM_DIRTY_IDLE_HOURS=168 _wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_DIRTY_FRESH"
expect_yes "a recently touched dirty tree keeps its caches" \
  test -d "$DIRTY_WT/node_modules"
age_tree "$DIRTY_WT"
OUT_DIRTY_OFF="$TMPDIR_ROOT/out-trim-dirty-off.txt"
CC_WJ_TRIM_DIRTY_IDLE_HOURS=0 _wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_DIRTY_OFF"
expect_yes "a zero window never trims a dirty tree" \
  test -d "$DIRTY_WT/node_modules"
for bad in x 999999; do
  CC_WJ_TRIM_DIRTY_IDLE_HOURS=$bad _wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_DIRTY_OFF"
  expect_yes "a malformed window ($bad) never trims a dirty tree" \
    test -d "$DIRTY_WT/node_modules"
done
OUT_DIRTY_OLD="$TMPDIR_ROOT/out-trim-dirty-old.txt"
CC_WJ_TRIM_DIRTY_IDLE_HOURS=0168 _wj_idle --repo "$IDLE_PRIMARY" --trim-regenerable --apply > "$OUT_DIRTY_OLD"
expect_no "an idle dirty tree loses its node_modules" \
  test -e "$DIRTY_WT/node_modules"
expect_yes "and keeps its untracked file" \
  test -f "$DIRTY_WT/draft.txt"
expect_yes "and its tracked edit" \
  grep -q edited "$DIRTY_WT/README"

# The positive control: old everywhere, so it is idle - and it stays idle although the
# janitor runs `git status` in it, which must not rewrite the index it is about to judge.
igit worktree add -q "$IDLE_ROOT/wt-old" -b old origin/main 2>/dev/null
age_tree "$IDLE_ROOT/wt-old"

# Every file old, but a branch switched a minute ago: only the git administrative files
# say so.
igit worktree add -q "$IDLE_ROOT/wt-switched" -b switched origin/main 2>/dev/null
age_tree "$IDLE_ROOT/wt-switched"
git -C "$IDLE_ROOT/wt-switched" switch -q -c switched-again

# Moved to another disk and linked back: git records the link.
igit worktree add -q "$IDLE_ROOT/wt-linked" -b linked origin/main 2>/dev/null
mv "$IDLE_ROOT/wt-linked" "$IDLE_ROOT/elsewhere"
ln -s "$IDLE_ROOT/elsewhere" "$IDLE_ROOT/wt-linked"
age_tree "$IDLE_ROOT/wt-linked"
echo fresh > "$IDLE_ROOT/elsewhere/fresh.txt"
echo 'fresh.txt' >> "$(git -C "$IDLE_ROOT/elsewhere" rev-parse --absolute-git-dir)/info/exclude" 2>/dev/null ||
  { mkdir -p "$(git -C "$IDLE_ROOT/elsewhere" rev-parse --git-common-dir)/info" &&
    echo 'fresh.txt' >> "$(git -C "$IDLE_ROOT/elsewhere" rev-parse --git-common-dir)/info/exclude"; }
touch -h -t 202001010000 "$IDLE_ROOT/wt-linked"

OUT_IDLE="$TMPDIR_ROOT/out-idle.txt"
CC_WJ_IDLE_HOURS=6 CC_WJ_REGENERABLE_FILES="fresh.txt" _wj_idle --repo "$IDLE_PRIMARY" > "$OUT_IDLE"
expect_yes "an old, landed, clean worktree is idle after the janitor's own git status" \
  file_after "$OUT_IDLE" "wt-old$" 2 "REMOVABLE"
expect_yes "a branch switched a minute ago is not idle" \
  file_after "$OUT_IDLE" "wt-switched$" 2 "KEEP(recent-activity)"
expect_yes "a worktree reached through a symlink is examined through the link" \
  file_after "$OUT_IDLE" "wt-linked$" 2 "KEEP(recent-activity)"

# ─── The re-check before removal asks every question again ───────────────────
#
# One stub, one action: its first open-file listing reports nobody, and on the second -
# the one taken right before removal - it runs $RACE_ACTION and still reports nobody.
ACT_STUBS="$TMPDIR_ROOT/stubs-act"
mkdir -p "$ACT_STUBS"
ACT_COUNT="$TMPDIR_ROOT/act-count"
export ACT_COUNT
cat > "$ACT_STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *)
    echo x >> "$ACT_COUNT"
    [ "$(wc -l < "$ACT_COUNT")" -eq 2 ] && eval "$RACE_ACTION" >/dev/null 2>&1
    printf 'p1\nn/dev/null\n' ;;
esac
STUB
chmod +x "$ACT_STUBS/lsof"

race_keeps() {
  local name="$1" hours="$2" action="$3" setup="${4:-:}" wt="$IDLE_ROOT/race-$1" out
  _wj_idle --repo "$IDLE_PRIMARY" --apply >/dev/null 2>&1
  igit worktree add -q "$wt" -b "race-$name" origin/main 2>/dev/null
  eval "${setup//@WT@/$wt}" >/dev/null 2>&1
  age_tree "$wt"
  : > "$ACT_COUNT"
  out="$TMPDIR_ROOT/out-race-$name.txt"
  RACE_ACTION="${action//@WT@/$wt}" CC_WJ_IDLE_HOURS="$hours" \
    PATH="$ACT_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --repo "$IDLE_PRIMARY" --apply > "$out" 2>&1
  grep -q "entered or changed between the scan and the removal" "$out" && [ -d "$wt" ]
}

expect_yes "untracked work written after the scan keeps the worktree" \
  race_keeps contents 0 'echo notes > "@WT@/notes.txt"'
expect_yes "a file touched after the scan keeps the worktree" \
  race_keeps idle 6 'echo later > "@WT@/second"' 'git -C "@WT@" update-index --assume-unchanged second'
expect_yes "a HEAD moved after the scan keeps the worktree" \
  race_keeps head 0 "git -C '@WT@' checkout -q --detach $I_FIRST"
expect_yes "a lock taken after the scan keeps the worktree" \
  race_keeps lock 0 'git -C "@WT@" worktree lock "@WT@"'

# ─── Git state that cannot be read ────────────────────────────────────────────

git_keep_unknown() { [ "$(_cc_wj_git_keep "$TMPDIR_ROOT/not-a-repo")" = "unknown" ]; }
expect_yes "a git state probe that fails answers unknown, not clean" git_keep_unknown

# ─── A negation or a character class in a declaration ────────────────────────

NEG_ROOT="$TMPDIR_ROOT/negation"
mkdir -p "$NEG_ROOT"
git init -q --bare "$NEG_ROOT/origin.git" -b main
git clone -q "$NEG_ROOT/origin.git" "$NEG_ROOT/primary" 2>/dev/null
ngit() { git -C "$NEG_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
printf 'logs/\n' > "$NEG_ROOT/primary/.gitignore"
# Written the way a .gitignore author writes it: everything in logs, except the notes.
printf 'logs\n!logs/keep.md\n' > "$NEG_ROOT/primary/.worktree-regenerable"
ngit add -A; ngit commit -qm base; ngit push -q origin main
ngit worktree add -q "$NEG_ROOT/wt-neg" -b neg origin/main 2>/dev/null
mkdir -p "$NEG_ROOT/wt-neg/logs"; echo keep > "$NEG_ROOT/wt-neg/logs/keep.md"
OUT_NEG="$TMPDIR_ROOT/out-negation.txt"
_wj_idle --repo "$NEG_ROOT/primary" > "$OUT_NEG"
expect_yes "a declaration file with a negation is not applied at all" \
  file_after "$OUT_NEG" "wt-neg$" 2 "KEEP(unrebuildable=1)"
expect_yes "and the run says why" \
  file_has "$OUT_NEG" "negation"

class_dropped() {
  [ -z "$(printf '[[:alpha:]][[:alpha:]]*\n[!]][!]]*\n[]]x*\n*[!]]]*\n(*|ab)\n(|ab)*\nab^*\nab~x*\n<1->ab*\n' | _cc_wj_names_a_path 1)" ] &&
    [ "$(printf 'logs/*.log\nmodel/one-api.db\n' | _cc_wj_names_a_path 1 | wc -l | tr -d ' ')" = 2 ]
}
expect_yes "a pattern with any bracket expression names no path, and ordinary ones still do" class_dropped

# ─── Sourced from zsh ─────────────────────────────────────────────────────────

if command -v zsh >/dev/null 2>&1; then
  # `$base:r` is a zsh modifier: "+refs/heads/$base:refs/..." fetched `mainefs/...`.
  zsh_fetches_base() {
    zsh -c 'source "$1" >/dev/null 2>&1; _cc_wj_prepare_base "$2" >/dev/null 2>&1; [ "$_CC_WJ_BASE_OK" = 1 ]' \
      _ "$WJ" "$IDLE_PRIMARY"
  }
  expect_yes "sourced from zsh, the base branch fetches" zsh_fetches_base
  zsh_report_is_clean() {
    local out stray
    out="$(CC_WJ_KEEP_PATH=/nonexistent PATH="$STUBS_IDLE:$PATH" \
      zsh -c 'source "$1" >/dev/null 2>&1; _cc_wj_run --repo "$2"' _ "$WJ" "$IDLE_PRIMARY" 2>&1)"
    # More than one worktree, or there is no second pass to print on.
    [ "$(printf '%s\n' "$out" | grep -c '^  WORKTREE')" -ge 2 ] || { printf '# incomplete zsh report:\n%s\n' "$out"; return 1; }
    # Positive control: the report ran and reached its summary.
    printf '%s\n' "$out" | grep -q '^Summary:' || { printf '# zsh report has no summary:\n%s\n' "$out"; return 1; }
    stray="$(printf '%s\n' "$out" | grep '^[a-z_]*=' || true)"
    [ -z "$stray" ] || { printf '# stray zsh output: %s\n' "$stray"; return 1; }
  }
  expect_yes "sourced from zsh, the report prints no stray variable assignments" zsh_report_is_clean
  zsh_session_refuses() {
    local out
    out="$(zsh -c 'source "$1" >/dev/null 2>&1; _cc_wj_run --session' _ "$WJ" 2>&1 </dev/null)"
    printf '%s\n' "$out" | grep -q "requires bash"
  }
  expect_yes "sourced from zsh, --session refuses rather than exec a wrong path" zsh_session_refuses
fi

# ─── The session's cwd comes from its hook input too ─────────────────────────

sgit worktree add -q "$S_ROOT/wt-cwd" -b cwd origin/main 2>/dev/null
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
printf '{"session_id":"x","hook_event_name":"SessionEnd","cwd":"%s","reason":"exit"}\n' "$S_ROOT/wt-cwd" |
  CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
expect_yes "the session sweep ran to its end" wait_session_end $((before_ends + 1))
last_sweep_says() {
  local section
  section="$(awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG")"
  printf '%s\n' "$section" | grep -A 2 -- "$1\$" > "$TMPDIR_ROOT/last-sweep.txt"
  grep -q -- "$2" "$TMPDIR_ROOT/last-sweep.txt"
}
expect_yes "the worktree named by the hook input's cwd is kept" \
  bash -c 'test -d "$1"' _ "$S_ROOT/wt-cwd"
expect_yes "and its own sweep reports it as this session's" \
  last_sweep_says "wt-cwd" "KEEP(this-session)"

# ─── Review round 3 ───────────────────────────────────────────────────────────

# Hook input: an open pipe must not hold the SessionEnd hook for longer than the bounded
# read, with or without perl.
session_stdin_bounded() {
  local start end
  start=$(date +%s)
  CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_OUTSIDE" \
    PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session < <(sleep 8)
  end=$(date +%s)
  [ $((end - start)) -lt 5 ]
}
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
expect_yes "an open stdin pipe does not hold the session launcher" session_stdin_bounded
expect_yes "the session sweep ran to its end" wait_session_end $((before_ends + 1))

# A cwd the parser cannot read means the session's own worktree is unknown: report only.
sgit worktree add -q "$S_ROOT/wt-unparsed" -b unparsed origin/main 2>/dev/null
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
printf '{"session_id":"x","cwd":"%s\\"quoted","reason":"exit"}\n' "$S_ROOT/wt-unparsed" |
  CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
expect_yes "the session sweep ran to its end" wait_session_end $((before_ends + 1))
expect_yes "an unparseable hook cwd turns the session sweep into a report" \
  bash -c 'test -d "$1"' _ "$S_ROOT/wt-unparsed"
awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG" > "$TMPDIR_ROOT/unparsed-sweep.txt"
expect_yes "and says why" file_has "$TMPDIR_ROOT/unparsed-sweep.txt" "no cwd could be parsed from the hook input"

# Names lsof spelled that could not be decoded: a non-ASCII or backslash path cannot be
# matched, so it is held; a plain one is still matched honestly.
UNDEC="$TMPDIR_ROOT/undecoded"
mkdir -p "$UNDEC"
printf '/elsewhere\n' > "$UNDEC/cwd"
printf '/elsewhere/x\n' > "$UNDEC/open"
expect_yes "undecoded names hold a non-ASCII path" _cc_wj_held "$UNDEC" "/nowhere/caf$(printf '\303\251')"
expect_yes "undecoded names hold a backslash path" _cc_wj_held "$UNDEC" '/nowhere/a\b'
expect_no "undecoded names do not hold a plain unmatched path" _cc_wj_held "$UNDEC" "/nowhere/plain"
: > "$UNDEC/decoded"
expect_no "decoded names do not hold a non-ASCII path nobody has" _cc_wj_held "$UNDEC" "/nowhere/caf$(printf '\303\251')"
# lsof spells a control character as `^A`, which no decoding turns back into the byte.
printf '/nowhere/a^Ab\n' >> "$UNDEC/cwd"
expect_yes "a path with a control character is held even when names were decoded" \
  _cc_wj_held "$UNDEC" "/nowhere/a$(printf '\001')b"

# A git that cannot list worktrees - older than 2.36, or failing - is not an empty repository.
REAL_GIT="$(command -v git)"
GIT_STUBS="$TMPDIR_ROOT/stubs-git"
mkdir -p "$GIT_STUBS"
GIT_ARGS_LOG="$TMPDIR_ROOT/git-args.log"
export GIT_ARGS_LOG REAL_GIT
cat > "$GIT_STUBS/git" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$GIT_ARGS_LOG"
case " $* " in
  *" worktree list "*) [ -n "${GIT_FAIL_LIST:-}" ] && { echo "error: unknown switch \`z'" >&2; exit 129; } ;;
  *" fetch "*) [ -n "${GIT_FETCH_SLEEP:-}" ] && sleep "$GIT_FETCH_SLEEP" ;;
esac
exec "$REAL_GIT" "$@"
STUB
chmod +x "$GIT_STUBS/git"
: > "$GIT_ARGS_LOG"
LIST_RC=0
GIT_FAIL_LIST=1 PATH="$GIT_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --repo "$S_PRIMARY" > "$TMPDIR_ROOT/out-nolist.txt" 2>&1 || LIST_RC=$?
expect_yes "a repository whose worktrees cannot be listed fails the run" test "$LIST_RC" -ne 0
expect_yes "and is named" file_has "$TMPDIR_ROOT/out-nolist.txt" "could not list the worktrees of"

# The report's fetch must not start git's automatic maintenance, whose gc prunes worktree
# records - a removal in a mode that removes nothing.
expect_yes "the base fetch disables automatic maintenance" \
  bash -c 'grep " fetch " "$1" | grep -q -- "--no-auto-maintenance"' _ "$GIT_ARGS_LOG"

base_fetch_uses_configured_bound() {
  local start end
  start=$(date +%s)
  GIT_FETCH_SLEEP=3 CC_WJ_FETCH_TIMEOUT_SECONDS=1 PATH="$GIT_STUBS:$PATH" \
    _cc_wj_prepare_base "$S_PRIMARY" >/dev/null 2>&1
  end=$(date +%s)
  [ $((end - start)) -lt 3 ] && [ "$_CC_WJ_BASE_OK" -eq 0 ] &&
    [ "$_CC_WJ_BASE_WHY" = "origin/main could not be fetched within 1s" ]
}
expect_yes "the base fetch obeys its configured bound and fails closed" \
  base_fetch_uses_configured_bound

# ─── Review round 4 ───────────────────────────────────────────────────────────

# bash 3.2's `read -t` discards what it read when it times out, so a hook that writes its
# JSON and leaves the pipe open delivered no cwd - and the session's worktree lost its keep.
sgit worktree add -q "$S_ROOT/wt-open" -b open-pipe origin/main 2>/dev/null
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
{ printf '{"session_id":"x","cwd":"%s","reason":"exit"}\n' "$S_ROOT/wt-open"; sleep 4; } |
  CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
expect_yes "the session sweep ran to its end" wait_session_end $((before_ends + 1))
awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG" > "$TMPDIR_ROOT/open-sweep.txt"
expect_yes "hook input written to a pipe left open still keeps its cwd" \
  bash -c 'test -d "$1"' _ "$S_ROOT/wt-open"
expect_yes "and that cwd was read, not lost to a timeout" \
  bash -c '! grep -q "no cwd could be parsed" "$1" && grep -A 2 -- "wt-open\$" "$1" | grep -q "KEEP(this-session)"' \
    _ "$TMPDIR_ROOT/open-sweep.txt"

# The parser took the last "cwd" in the input, so a nested one replaced the top-level cwd,
# non-empty, and nothing flagged it. Which one is top-level cannot be told without parsing
# JSON, so two of them - in either order - are not trusted.
sgit worktree add -q "$S_ROOT/wt-twice" -b twice origin/main 2>/dev/null
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
printf '{"extra":{"cwd":"%s"},"cwd":"%s"}\n' "$S_PRIMARY" "$S_ROOT/wt-twice" |
  CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
expect_yes "the session sweep ran to its end" wait_session_end $((before_ends + 1))
awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG" > "$TMPDIR_ROOT/twice-sweep.txt"
expect_yes "hook input naming cwd twice is not trusted" \
  bash -c 'test -d "$1" && grep -q "no cwd could be parsed" "$2"' _ "$S_ROOT/wt-twice" "$TMPDIR_ROOT/twice-sweep.txt"

# Hook input that could not be read at all is not a session without a worktree of its own.
sgit worktree add -q "$S_ROOT/wt-silent" -b silent origin/main 2>/dev/null
before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session </dev/null
expect_yes "and that sweep ran to its end" wait_session_end $((before_ends + 1))
awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG" > "$TMPDIR_ROOT/silent-sweep.txt"
expect_yes "a non-terminal stdin without a cwd turns the session sweep into a report" \
  bash -c 'test -d "$1" && grep -q "no cwd could be parsed" "$2"' _ "$S_ROOT/wt-silent" "$TMPDIR_ROOT/silent-sweep.txt"

# ─── Review round 5 ───────────────────────────────────────────────────────────

# Each applying sweep below would remove a fresh landed worktree if the session's own
# checkout were not in doubt, so a kept one shows the sweep only reported.
# A kept worktree alone would also pass for a sweep that died before judging anything, so
# the sweep must also have ended - wait_session_end counts its own end line - and said why
# it only reported.
session_reports_for() {
  local name="$1" json="$2" why="$3" wt="$S_ROOT/wt-$1" section
  sgit worktree add -q "$wt" -b "r5-$name" origin/main 2>/dev/null
  before_ends="$(grep -c 'session sweep ended' "$S_LOG" 2>/dev/null)"
  printf '%s\n' "${json//@WT@/$wt}" |
    CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$S_LOG" CLAUDE_PROJECT_DIR="$S_PRIMARY" \
    PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
  wait_session_end $((before_ends + 1)) || return 1
  section="$(awk -v n="$before_ends" '/session sweep ended/ { c++ } c >= n' "$S_LOG")"
  case "$section" in *"$why"*) ;; *) return 1 ;; esac
  test -d "$wt"
}

in_dir() { (cd "$1" && shift && "$@"); }

# A relative cwd resolves against whatever directory the launcher happens to stand in -
# here a directory that exists and covers no worktree, so it would pass for a real cwd.
expect_yes "a relative hook cwd turns the session sweep into a report" \
  in_dir "$S_ROOT" session_reports_for relative '{"cwd":"."}' "no cwd could be parsed"

# The session stood in a directory it deleted before exiting: its worktree is still its own.
expect_yes "a hook cwd that no longer exists turns the session sweep into a report" \
  session_reports_for gone '{"cwd":"@WT@/build-deleted"}' "does not resolve"

# Input longer than a SessionEnd payload is not read to the end: bash 3.2 appends each
# character in quadratic time and 70K bytes took 77 seconds, past the hook's deadline.
# The cwd comes first, so what is cut off is where a second "cwd" would have been seen.
long_input_bounded() {
  local pad start end
  pad="$(printf '%09000d' 0)"
  start=$(date +%s)
  session_reports_for long "{\"cwd\":\"$S_PRIMARY\",\"pad\":\"$pad\"}" "no cwd could be parsed" || return 1
  end=$(date +%s)
  [ $((end - start)) -lt 20 ]
}
expect_yes "hook input past the size bound is not trusted" long_input_bounded

# ─── An accepted task: the claude-task-done annotation ───────────────────────
#
# The dev loop writes `claude-task-done` beside `claude-task-worktree`, in the worktree's own
# git dir, once its task is accepted and live. That worktree is then judged without its
# recent-session lease and without the idle window, and by every other gate as before. Each
# fixture is landed and was written seconds ago, inside the 48-hour window these runs use,
# and most carry a recent Claude session of their own, so every one of them is kept unless a
# valid annotation releases it.

D_ROOT="$TMPDIR_ROOT/done"
D_PRIMARY="$D_ROOT/primary"
D_PROJECTS="$D_ROOT/claude-projects"
D_SESSIONS="$D_ROOT/claude-sessions"
mkdir -p "$D_PROJECTS/p" "$D_SESSIONS"
git init -q --bare "$D_ROOT/origin.git" -b main
git clone -q "$D_ROOT/origin.git" "$D_PRIMARY" 2>/dev/null
dgit() { git -C "$D_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$D_PRIMARY/README"; dgit add README; dgit commit -qm base
echo y > "$D_PRIMARY/second"; dgit add second; dgit commit -qm second; dgit push -q origin main
D_OLD="$(dgit rev-parse HEAD~1)"

d_wt() { dgit worktree add -q -b "$1" "$D_ROOT/$1" origin/main 2>/dev/null; }
d_head() { git -C "$1" rev-parse HEAD; }
# The annotation as the dev loop writes it. A second argument replaces its head= line.
d_annotate() {
  printf 'issue=2548\n%s\nstate=done\nat=2026-09-24T04:00:00Z\n' "${2:-head=$(d_head "$1")}" \
    > "$(git -C "$1" rev-parse --absolute-git-dir)/claude-task-done"
}
d_sid() { printf 'dddddddd-0000-4000-8000-%012d' "$1"; }
# A recent Claude session that last stood in the worktree: a lease by cwd.
d_cwd_lease() {
  printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$(d_sid "$2")" "$1" \
    > "$D_PROJECTS/p/$(d_sid "$2").jsonl"
}
# One that stood in the primary checkout and named the worktree in a tool call.
d_tool_lease() {
  local sid
  sid="$(d_sid "$2")"
  printf '%s\n' \
    "{\"type\":\"user\",\"sessionId\":\"$sid\",\"cwd\":\"$D_PRIMARY\",\"message\":{\"content\":\"finish task\"}}" \
    "{\"type\":\"assistant\",\"sessionId\":\"$sid\",\"cwd\":\"$D_PRIMARY\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"input\":{\"workdir\":\"$1\"}}]}}" \
    > "$D_PROJECTS/p/$sid.jsonl"
}

d_wt leased-plain;   d_cwd_lease "$D_ROOT/leased-plain" 1
d_wt leased-done;    d_cwd_lease "$D_ROOT/leased-done" 2;    d_annotate "$D_ROOT/leased-done"
# Old, or the idle gate keeps it first: a structured-tool-call lease is asked only of a
# worktree every cheaper gate would let go.
d_wt tool-plain;     d_tool_lease "$D_ROOT/tool-plain" 3;    age_tree "$D_ROOT/tool-plain"
d_wt tool-done;      d_tool_lease "$D_ROOT/tool-done" 4;     d_annotate "$D_ROOT/tool-done"
d_wt stale-done;     d_cwd_lease "$D_ROOT/stale-done" 5;     d_annotate "$D_ROOT/stale-done" "head=$D_OLD"
d_wt malformed-done; d_cwd_lease "$D_ROOT/malformed-done" 6
d_annotate "$D_ROOT/malformed-done" "head=$(d_head "$D_ROOT/malformed-done" | tr a-f A-F)"
dgit worktree add -q --detach "$D_ROOT/detached-done" origin/main 2>/dev/null
d_cwd_lease "$D_ROOT/detached-done" 7; d_annotate "$D_ROOT/detached-done"
d_wt dirty-done;     d_annotate "$D_ROOT/dirty-done";        echo wip > "$D_ROOT/dirty-done/wip.txt"
d_wt unlanded-done;  echo u > "$D_ROOT/unlanded-done/u.txt"
git -C "$D_ROOT/unlanded-done" -c user.email=t@t -c user.name=t add u.txt
git -C "$D_ROOT/unlanded-done" -c user.email=t@t -c user.name=t commit -qm "not on the base"
d_annotate "$D_ROOT/unlanded-done"
d_wt held-done;      d_annotate "$D_ROOT/held-done"
d_wt claimed-done;   d_annotate "$D_ROOT/claimed-done"
# A live Claude session standing in claimed-done: its pid is alive and its command line
# carries its session id, which is what the registry scan verifies.
D_LIVE_SID="$(d_sid 99)"
python3 -c 'import time; time.sleep(120)' "$D_LIVE_SID" </dev/null >/dev/null 2>&1 &
D_LIVE_PID=$!
printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$D_LIVE_PID" "$D_LIVE_SID" "$D_ROOT/claimed-done" \
  > "$D_SESSIONS/$D_LIVE_PID.json"
printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$D_LIVE_SID" "$D_ROOT/claimed-done" \
  > "$D_PROJECTS/p/$D_LIVE_SID.jsonl"

# Isolated from the installed policy file. D_STUBS, when set, goes ahead of the usual stubs.
_wj_done() {
  CC_WJ_CONFIG="$D_ROOT/no-config" CC_WJ_IDLE_HOURS=48 CC_WJ_SESSION_GRACE_HOURS=48 \
    CC_WJ_CLAUDE_PROJECTS="$D_PROJECTS" CC_WJ_CLAUDE_SESSIONS="$D_SESSIONS" \
    PATH="${D_STUBS:+$D_STUBS:}$STUBS_IDLE:$PATH" bash "$WJ" "$@" 2>&1
}
# One worktree's lines of a report: its WORKTREE line up to the next one.
d_block() {
  awk -v tail="/$2" '
    /^  WORKTREE  / { on = (substr($0, length($0) - length(tail) + 1) == tail) }
    /^$/ { on = 0 }
    on' "$1"
}
d_says() { d_block "$1" "$2" | grep -qF -- "$3"; }
# <report> <worktree> <classification> <done line: yes|no>. Both are asked of the same
# block, so a worktree missing from the report fails instead of passing the "no" half.
d_judged() {
  local block
  block="$(d_block "$1" "$2")"
  printf '%s\n' "$block" | grep -qxF "    classification: $3" || return 1
  if [ "$4" = yes ]; then
    printf '%s\n' "$block" |
      grep -qxF "    done: claude-task-done at HEAD $(d_head "$D_ROOT/$2" | cut -c1-12)"
  else
    ! printf '%s\n' "$block" | grep -q 'done:'
  fi
}

printf 'p1\nn/\np4343\nn%s\n' "$(phys "$D_ROOT/held-done")" > "$LSOF_CWD_FILE"
OUT_D="$TMPDIR_ROOT/out-done.txt"
_wj_done --repo "$D_PRIMARY" > "$OUT_D"

# The fixtures are evidence only if they produce the leases and the claim they describe.
expect_yes "the cwd lease fixture is a recent Claude session lease" \
  d_says "$OUT_D" leased-plain "session lease: recent Claude session $(d_sid 1)"
expect_yes "the tool lease fixture is a structured-tool-call lease" \
  d_says "$OUT_D" tool-plain "scope=structured-tool-call"
expect_yes "without the annotation a leased worktree is kept, as before" \
  d_judged "$OUT_D" leased-plain "KEEP(recent-session)" no
expect_yes "an accepted task is removable although a session named it and it changed within the idle window" \
  d_judged "$OUT_D" leased-done REMOVABLE yes
expect_yes "a structured-tool-call lease keeps a worktree without the annotation" \
  d_judged "$OUT_D" tool-plain "KEEP(recent-session)" no
expect_yes "and does not keep an accepted one" \
  d_judged "$OUT_D" tool-done REMOVABLE yes
expect_yes "an annotation naming an earlier commit is ignored" \
  d_judged "$OUT_D" stale-done "KEEP(recent-session)" no
expect_yes "a malformed annotation is ignored" \
  d_judged "$OUT_D" malformed-done "KEEP(recent-session)" no
expect_yes "an annotation on a detached HEAD is ignored" \
  d_judged "$OUT_D" detached-done "KEEP(recent-session)" no
expect_yes "an annotated worktree holding uncommitted work is kept, and not taken as done" \
  d_judged "$OUT_D" dirty-done "KEEP(unrebuildable=1)" no
expect_yes "an annotated worktree whose work has not landed is kept" \
  d_judged "$OUT_D" unlanded-done "KEEP(unlanded)" yes
expect_yes "an annotated worktree a process holds is kept" \
  d_judged "$OUT_D" held-done "KEEP(active-session)" yes
expect_yes "an annotated worktree a live session claims is kept" \
  d_judged "$OUT_D" claimed-done "KEEP(active-session)" yes
expect_yes "and the claim that kept it is the live session's" \
  d_says "$OUT_D" claimed-done "active claim: active Claude session $D_LIVE_SID"

OUT_DA="$TMPDIR_ROOT/out-done-apply.txt"
_wj_done --repo "$D_PRIMARY" --apply > "$OUT_DA"
lsof_default
expect_yes "--apply removes the accepted task's worktree" \
  d_says "$OUT_DA" leased-done "→ removed"
expect_no "which is gone" test -d "$D_ROOT/leased-done"
expect_yes "and the accepted one a tool call named" \
  d_says "$OUT_DA" tool-done "→ removed"
expect_no "which is gone too" test -d "$D_ROOT/tool-done"
expect_yes "and leaves both branches" \
  bash -c 'git -C "$1" show-ref --verify --quiet refs/heads/leased-done &&
           git -C "$1" show-ref --verify --quiet refs/heads/tool-done' _ "$D_PRIMARY"
d_all_kept() {
  local n
  for n in leased-plain tool-plain stale-done malformed-done detached-done dirty-done \
           unlanded-done held-done claimed-done; do
    [ -d "$D_ROOT/$n" ] || { printf '# removed: %s\n' "$n"; return 1; }
  done
}
expect_yes "and removes no worktree it kept" d_all_kept
kill "$D_LIVE_PID" 2>/dev/null
wait "$D_LIVE_PID" 2>/dev/null

# The annotation waives two of the questions asked again right before a removal, so it has
# to hold then too. Withdrawn while the sweep refreshes its session scan for that removal,
# the worktree is judged by its lease again, and kept.
DR_ROOT="$TMPDIR_ROOT/done-race"
git init -q --bare "$DR_ROOT/origin.git" -b main
git clone -q "$DR_ROOT/origin.git" "$DR_ROOT/primary" 2>/dev/null
git -C "$DR_ROOT/primary" -c user.email=t@t -c user.name=t commit -q --allow-empty -m base
git -C "$DR_ROOT/primary" push -q origin main
git -C "$DR_ROOT/primary" worktree add -q -b race-done "$DR_ROOT/race-done" origin/main 2>/dev/null
d_cwd_lease "$DR_ROOT/race-done" 8; d_annotate "$DR_ROOT/race-done"
mkdir -p "$DR_ROOT/codex-locks"
D_RACE_STUBS="$TMPDIR_ROOT/stubs-done-race"
D_RACE_COUNT="$TMPDIR_ROOT/done-race-count"
mkdir -p "$D_RACE_STUBS"
: > "$D_RACE_COUNT"
export D_RACE_COUNT
# Every session scan lists the (empty) Codex lock registry once. The second listing is the
# refresh taken right before the removal, and it withdraws the annotation.
cat > "$D_RACE_STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" +D "*)
    echo x >> "$D_RACE_COUNT"
    [ "$(wc -l < "$D_RACE_COUNT")" -eq 2 ] && eval "$RACE_ACTION" >/dev/null 2>&1
    exit 1 ;;
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *) printf 'p1\nn/dev/null\n' ;;
esac
STUB
chmod +x "$D_RACE_STUBS/lsof"
OUT_DR="$TMPDIR_ROOT/out-done-race.txt"
D_STUBS="$D_RACE_STUBS" CC_WJ_CODEX_LOCKS="$DR_ROOT/codex-locks" \
  RACE_ACTION="rm -f '$(git -C "$DR_ROOT/race-done" rev-parse --absolute-git-dir)/claude-task-done'" \
  _wj_done --repo "$DR_ROOT/primary" --apply > "$OUT_DR"
expect_yes "the annotation held when the worktree was judged" \
  d_says "$OUT_DR" race-done "classification: REMOVABLE"
expect_yes "an annotation withdrawn before the removal leaves the worktree to its lease" \
  bash -c 'grep -q "recent-session lease appeared before removal" "$1" && [ -d "$2" ]' \
    _ "$OUT_DR" "$DR_ROOT/race-done"

# The validity rule itself, one annotation at a time.
git -C "$DR_ROOT/primary" worktree add -q -b unit-done "$DR_ROOT/unit-done" origin/main 2>/dev/null
U_WT="$DR_ROOT/unit-done"
U_GD="$(git -C "$U_WT" rev-parse --absolute-git-dir)"
U_HEAD="$(d_head "$U_WT")"
done_is() { # <want> <annotation content, or - for none>
  rm -f "$U_GD/claude-task-done"
  [ "$2" = - ] || printf '%s' "$2" > "$U_GD/claude-task-done"
  [ "$(_cc_wj_done "$U_WT")" = "$1" ]
}
expect_yes "no annotation is not done"                       done_is no -
expect_yes "one head= naming HEAD, on a branch, is done"     done_is yes "head=$U_HEAD"$'\n'
expect_yes "so is one without a final newline"               done_is yes "issue=1"$'\n'"head=$U_HEAD"
expect_yes "an empty annotation is not done"                 done_is no ""
expect_yes "an annotation without head= is not done"         done_is no $'issue=1\nstate=done\n'
expect_yes "a short head is not done"                        done_is no "head=${U_HEAD:0:39}"$'\n'
expect_yes "an uppercase head is not done" \
  done_is no "head=$(printf '%s' "$U_HEAD" | tr a-f A-F)"$'\n'
expect_yes "a head ending in a carriage return is not done"  done_is no "head=$U_HEAD"$'\r\n'
expect_yes "a head followed by more text is not done"        done_is no "head=$U_HEAD x"$'\n'
expect_yes "two head= lines are not done, even agreeing"     done_is no "head=$U_HEAD"$'\n'"head=$U_HEAD"$'\n'
expect_yes "a well-formed head that is not HEAD is not done" done_is no "head=$D_OLD"$'\n'
git -C "$U_WT" checkout -q --detach 2>/dev/null
expect_yes "the annotated commit on a detached HEAD is not done" done_is no "head=$U_HEAD"$'\n'

# ─── A record the repository keeps a copy of: archive: ────────────────────────
#
# stima-api's staging preflight refuses to run without a hand-written, ignored
# `.canary-window-plan` in the worktree. Nothing rebuilds it, so it kept 14 landed worktrees
# on 2026-09-24, with ten more a day. Declared `archive:`, it is copied out and checked, and
# then leaves with the worktree.

A_ROOT="$TMPDIR_ROOT/archive"
A_PRIMARY="$A_ROOT/primary"
A_STORE="$A_ROOT/store"
mkdir -p "$A_ROOT"
git init -q --bare "$A_ROOT/origin.git" -b main
git clone -q "$A_ROOT/origin.git" "$A_PRIMARY" 2>/dev/null
agit() { git -C "$A_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
printf '.canary-window-plan\n*.plan\n*.key\nnotes.md\n' > "$A_PRIMARY/.gitignore"
# A tracked file in sub/, or git collapses it to `!! sub/` and no name inside is seen.
mkdir -p "$A_PRIMARY/sub"; echo s > "$A_PRIMARY/sub/README"
printf '# kept as a copy\narchive: /.canary-window-plan\narchive:*.plan\narchive:*.key\narchive:*\n' \
  > "$A_PRIMARY/.worktree-regenerable"
agit add -A; agit commit -qm base; agit push -q origin main
a_wt() { agit worktree add -q -b "$1" "$A_ROOT/$1" origin/main 2>/dev/null; echo "$A_ROOT/$1"; }
A_PLAN=$(a_wt wt-plan)
printf 'no-window: docs only\n' > "$A_PLAN/.canary-window-plan"
printf 'nested\n' > "$A_PLAN/sub/x.plan"
A_BIG=$(a_wt wt-big);   head -c 2048 /dev/zero > "$A_BIG/big.plan"
A_KEY=$(a_wt wt-key);   echo k > "$A_KEY/deploy.key"
A_LINK=$(a_wt wt-link); ln -s "$A_PLAN/.canary-window-plan" "$A_LINK/link.plan"
# Named by nothing but `archive:*`, which names no path and must discount nothing.
A_NOTES=$(a_wt wt-notes); echo n > "$A_NOTES/notes.md"

# A_AT replaces the archive directory, A_MAX the size limit, A_STUBS goes ahead of the stubs.
_wj_arc() {
  CC_WJ_ARCHIVE_DIR="${A_AT:-$A_STORE}" CC_WJ_ARCHIVE_MAX_BYTES="${A_MAX:-1024}" \
    PATH="${A_STUBS:+$A_STUBS:}$STUBS_IDLE:$PATH" bash "$WJ" --repo "$A_PRIMARY" "$@" 2>&1
}
OUT_A="$TMPDIR_ROOT/out-archive.txt"
_wj_arc > "$OUT_A"

expect_yes "a worktree holding only declared records is REMOVABLE" \
  d_says "$OUT_A" wt-plan "classification: REMOVABLE"
expect_yes "and the report names what a removal will copy" \
  d_says "$OUT_A" wt-plan "archive on removal: .canary-window-plan; sub/x.plan"
expect_yes "a declared record over the size limit keeps the worktree" \
  d_says "$OUT_A" wt-big "big.plan (declared archive:, but larger than 1024 bytes)"
expect_yes "a credential-shaped name is never copied out" \
  d_says "$OUT_A" wt-key "deploy.key (declared archive:, but credential-shaped)"
expect_yes "nor is a symlink" \
  d_says "$OUT_A" wt-link "link.plan (declared archive:, but not a regular file)"
expect_yes "an archive: pattern that names no path is dropped, and said so with its prefix" \
  file_has "$OUT_A" "name no path: archive:\\*"
expect_yes "a file only a pattern naming no path would match keeps its worktree" \
  d_says "$OUT_A" wt-notes "kept by: !! notes.md"
expect_yes "a report copies nothing" test ! -e "$A_STORE"

# The copy list is all that stands between a discounted record and its deletion, so a
# record that cannot be listed keeps the worktree - and says so without stray noise.
append_failure_pins() {
  local out
  out="$(_CC_WJ_ARCHIVED=.canary-window-plan _cc_wj_pins "$A_PLAN" "$A_ROOT/no-such-dir/list" 2>&1)"
  printf '%s\n' "$out" |
    grep -qF '!! .canary-window-plan (declared archive:, but it could not be listed for the copy)' &&
    ! printf '%s\n' "$out" | grep -q 'No such file'
}
expect_yes "a record the copy list cannot hold keeps the worktree, quietly" append_failure_pins

# Named after the repository itself, whatever spelling of its path the run was given.
archive_dir_names_the_repo() {
  printf '.canary-window-plan\n' > "$A_ROOT/unit-list"
  CC_WJ_ARCHIVE_DIR="$A_ROOT/unit-store" \
    _cc_wj_archive_files "$A_PRIMARY/." "$A_PLAN" "$A_ROOT/unit-list" >/dev/null 2>&1 || return 1
  case "$_CC_WJ_ARCHIVE_DEST" in "$A_ROOT/unit-store/primary/wt-plan-"*) ;; *) return 1 ;; esac
}
expect_yes "the archive directory is the repository's name, not a spelling of its path" \
  archive_dir_names_the_repo

OUT_AMAX="$TMPDIR_ROOT/out-archive-max.txt"
A_MAX=1MB _wj_arc > "$OUT_AMAX"
expect_yes "a size limit that is not a number makes nothing archivable" \
  d_says "$OUT_AMAX" wt-plan "(declared archive:, but CC_WJ_ARCHIVE_MAX_BYTES is not a number)"

# An older janitor has no archive: lines. It drops one as a pattern naming no path, so the
# record goes on keeping its worktree.
old_janitor_drops_it() {
  [ -z "$(printf 'archive:.canary-window-plan\n' | _cc_wj_names_a_path 1)" ]
}
expect_yes "the prefix is not a character a plain pattern may contain" old_janitor_drops_it

if command -v zsh >/dev/null 2>&1; then
  # Captured first: `grep -q` leaving early would fail the pipeline on the writer's SIGPIPE.
  zsh_names_the_archive() {
    local out
    out="$(CC_WJ_ARCHIVE_DIR="$A_STORE" CC_WJ_ARCHIVE_MAX_BYTES=1024 CC_WJ_KEEP_PATH=/nonexistent \
      PATH="$STUBS_IDLE:$PATH" zsh -c 'source "$1" >/dev/null 2>&1; _cc_wj_run --repo "$2"' \
      _ "$WJ" "$A_PRIMARY" 2>&1)"
    printf '%s\n' "$out" | grep -qF "archive on removal: .canary-window-plan; sub/x.plan"
  }
  expect_yes "sourced from zsh, the archive declaration is read the same way" zsh_names_the_archive
fi

: > "$A_ROOT/blocker"
OUT_AFAIL="$TMPDIR_ROOT/out-archive-fail.txt"
A_AT="$A_ROOT/blocker/store" _wj_arc --apply > "$OUT_AFAIL"
expect_yes "an archive that cannot be written keeps the worktree" \
  d_says "$OUT_AFAIL" wt-plan "→ kept: archiving"
expect_yes "and its records are where they were" test -f "$A_PLAN/.canary-window-plan"

# A copy that differs from its source is no copy.
A_CP_STUBS="$A_ROOT/stubs-cp"
mkdir -p "$A_CP_STUBS"
cat > "$A_CP_STUBS/cp" <<'STUB'
#!/usr/bin/env bash
for last; do :; done
printf 'not the same\n' > "$last"
STUB
chmod +x "$A_CP_STUBS/cp"
OUT_ACP="$TMPDIR_ROOT/out-archive-cp.txt"
A_AT="$A_ROOT/store-cp" A_STUBS="$A_CP_STUBS" _wj_arc --apply > "$OUT_ACP"
expect_yes "a copy that differs from its source keeps the worktree" \
  d_says "$OUT_ACP" wt-plan "→ kept: archiving"
expect_yes "and its records are where they were, again" test -f "$A_PLAN/.canary-window-plan"

# The removal, with a record written between the inventory and the removal: the recheck's
# process scan writes it, so only a list read after that scan can contain it.
: > "$ACT_COUNT"
OUT_AOK="$TMPDIR_ROOT/out-archive-apply.txt"
RACE_ACTION="printf 'late\\n' > '$A_PLAN/sub/late.plan'" A_STUBS="$ACT_STUBS" \
  _wj_arc --apply > "$OUT_AOK"
A_DEST="$(find "$A_STORE/primary" -mindepth 1 -maxdepth 1 -type d -name 'wt-plan-*' 2>/dev/null)"
expect_yes "--apply says where the records went" \
  d_says "$OUT_AOK" wt-plan "→ archived 3 file(s) to $A_DEST"
copied_is() { [ "$(cat "$A_DEST/$1" 2>/dev/null)" = "$2" ]; }
expect_yes "the copies are the records, byte for byte" \
  copied_is .canary-window-plan "no-window: docs only"
expect_yes "including one in a subdirectory" copied_is sub/x.plan nested
expect_yes "a record written after the inventory is copied too" copied_is sub/late.plan late
index_names_the_copy() {
  tail -n 1 "$A_STORE/index.tsv" | awk -F'\t' -v d="$A_DEST" '
    $2 ~ /\/wt-plan$/ && $3 == "wt-plan" && length($4) == 40 && $5 == d { f = 1 }
    END { exit !f }'
}
expect_yes "the index names the worktree, its branch, its HEAD and the copy" index_names_the_copy
expect_yes "then the worktree is removed" test ! -e "$A_PLAN"
expect_yes "and its branch remains" agit show-ref --verify -q refs/heads/wt-plan
expect_yes "the worktrees whose records could not be copied remain" \
  bash -c '[ -e "$1/big.plan" ] && [ -e "$2/deploy.key" ] && [ -L "$3/link.plan" ]' \
  _ "$A_BIG" "$A_KEY" "$A_LINK"

# A plain line naming the same record must not delete it uncopied: archive: is asked first,
# and a directory a plain line discounts whole is kept while an archive: pattern may reach
# into it.
O_ROOT="$TMPDIR_ROOT/archive-overlap"
O_PRIMARY="$O_ROOT/primary"
mkdir -p "$O_ROOT"
git init -q --bare "$O_ROOT/origin.git" -b main
git clone -q "$O_ROOT/origin.git" "$O_PRIMARY" 2>/dev/null
ogit() { git -C "$O_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
printf '*.log\nlogs/\n' > "$O_PRIMARY/.gitignore"
printf '*.log\nlogs\narchive:keep.log\narchive:logs/notes.md\n' > "$O_PRIMARY/.worktree-regenerable"
ogit add -A; ogit commit -qm base; ogit push -q origin main
o_wt() { ogit worktree add -q -b "$1" "$O_ROOT/$1" origin/main 2>/dev/null; echo "$O_ROOT/$1"; }
O_FILE=$(o_wt wt-ofile); echo keep > "$O_FILE/keep.log"; echo other > "$O_FILE/other.log"
O_DIR=$(o_wt wt-odir); mkdir -p "$O_DIR/logs"; echo n > "$O_DIR/logs/notes.md"; : > "$O_DIR/logs/api.log"
_wj_over() {
  CC_WJ_ARCHIVE_DIR="$O_ROOT/store" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$O_PRIMARY" "$@" 2>&1
}
OUT_O="$TMPDIR_ROOT/out-archive-overlap.txt"
_wj_over > "$OUT_O"
expect_yes "a record a plain line also names is copied, not deleted" \
  d_says "$OUT_O" wt-ofile "archive on removal: keep.log"
expect_yes "and what only the plain line names is still discounted without a copy" \
  d_judged "$OUT_O" wt-ofile REMOVABLE no
expect_yes "a declared directory an archive: pattern reaches into is walked for its records" \
  d_says "$OUT_O" wt-odir "archive on removal: logs/notes.md"
OUT_OA="$TMPDIR_ROOT/out-archive-overlap-apply.txt"
_wj_over --apply > "$OUT_OA"
O_DEST="$(find "$O_ROOT/store/primary" -mindepth 1 -maxdepth 1 -type d -name 'wt-ofile-*' 2>/dev/null)"
expect_yes "--apply copies the overlapping record and nothing the plain line owns" \
  bash -c '[ "$(cat "$1/keep.log")" = keep ] && [ ! -e "$1/other.log" ] && [ ! -e "$2" ]' \
  _ "$O_DEST" "$O_FILE"
O_DDEST="$(find "$O_ROOT/store/primary" -mindepth 1 -maxdepth 1 -type d -name 'wt-odir-*' 2>/dev/null)"
expect_yes "and copies the walked directory's record, not what the plain line owns, then removes it" \
  bash -c '[ "$(cat "$1/logs/notes.md")" = n ] && [ ! -e "$1/logs/api.log" ] && [ ! -e "$2" ]' \
  _ "$O_DDEST" "$O_DIR"

# The reach check fails closed. A declared directory whose name awk cannot take (a newline)
# and one discounted file by file rather than whole are both kept while an archive: pattern
# may name a path inside them.
RCH_ROOT="$TMPDIR_ROOT/archive-reach"
RCH_PRIMARY="$RCH_ROOT/primary"
mkdir -p "$RCH_ROOT"
git init -q --bare "$RCH_ROOT/origin.git" -b main
git clone -q "$RCH_ROOT/origin.git" "$RCH_PRIMARY" 2>/dev/null
rchgit() { git -C "$RCH_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
printf 'nl*\nnotes/\n' > "$RCH_PRIMARY/.gitignore"
printf 'nl*\nnotes/*.md\narchive:*.md\n' > "$RCH_PRIMARY/.worktree-regenerable"
rchgit add -A; rchgit commit -qm base; rchgit push -q origin main
rch_wt() { rchgit worktree add -q -b "$1" "$RCH_ROOT/$1" origin/main 2>/dev/null; echo "$RCH_ROOT/$1"; }
RCH_NL=$(rch_wt wt-newline)
mkdir -p "$RCH_NL/nl"$'\n'"x"; echo n > "$RCH_NL/nl"$'\n'"x/n.md"
RCH_EACH=$(rch_wt wt-each); mkdir -p "$RCH_EACH/notes"; echo a > "$RCH_EACH/notes/a.md"
OUT_RCH="$TMPDIR_ROOT/out-archive-reach.txt"
CC_WJ_ARCHIVE_DIR="$RCH_ROOT/store" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$RCH_PRIMARY" > "$OUT_RCH" 2>&1
expect_yes "a declared directory whose name awk cannot take is kept, not discounted" \
  d_says "$OUT_RCH" wt-newline "nl?x/ (declared archive:, but a name in it holds a newline)"
expect_no "and the check writes nothing to stderr" file_has "$OUT_RCH" "newline in string"
expect_yes "a directory discounted file by file is walked when an archive: pattern may reach in" \
  d_says "$OUT_RCH" wt-each "archive on removal: notes/a.md"
# And a reach check that fails, for whatever reason, answers nothing: the directory stays.
RCH_STUBS="$RCH_ROOT/stubs-awk"
mkdir -p "$RCH_STUBS"
cat > "$RCH_STUBS/awk" <<STUB
#!/usr/bin/env bash
case "\$*" in *'ENVIRON["D"]'*) exit 2 ;; esac
exec "$(command -v awk)" "\$@"
STUB
chmod +x "$RCH_STUBS/awk"
OUT_RCH_FAIL="$TMPDIR_ROOT/out-archive-reach-fail.txt"
CC_WJ_ARCHIVE_DIR="$RCH_ROOT/store" PATH="$RCH_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$RCH_PRIMARY" > "$OUT_RCH_FAIL" 2>&1
expect_yes "a reach check that fails keeps the directory" \
  d_says "$OUT_RCH_FAIL" wt-each "notes/ (declared, but an archive: pattern may name a path inside it)"

# A directory nothing declares but an archive: pattern reaches into is walked, not pinned.
# stima-api's `.codex/evidence/` holds records merged docs cite; pinned whole, it kept 25
# landed worktrees on 2026-10-18 (#5284). Every file inside is judged as an ignored file is:
# archivable records are copied, what a plain line declares is discounted, and anything
# else - a file over the limit, a credential-shaped name, a symlink, an undeclared file, a
# walk that fails or runs past its bound - keeps the worktree, named.
EV_ROOT="$TMPDIR_ROOT/archive-walk"
EV_PRIMARY="$EV_ROOT/primary"
mkdir -p "$EV_ROOT"
git init -q --bare "$EV_ROOT/origin.git" -b main
git clone -q "$EV_ROOT/origin.git" "$EV_PRIMARY" 2>/dev/null
evgit() { git -C "$EV_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
mkdir -p "$EV_PRIMARY/.codex"; echo r > "$EV_PRIMARY/.codex/README"
printf '.codex/*\n!.codex/README\n' > "$EV_PRIMARY/.gitignore"
printf 'archive:.codex/evidence\narchive:.codex/evidence/9/venv/notes.md\n.codex/evidence/*/venv\n' \
  > "$EV_PRIMARY/.worktree-regenerable"
evgit add -A; evgit commit -qm base; evgit push -q origin main
ev_wt() {
  evgit worktree add -q -b "$1" "$EV_ROOT/$1" origin/main 2>/dev/null
  mkdir -p "$EV_ROOT/$1/.codex/evidence/2303"; echo "proof $1" > "$EV_ROOT/$1/.codex/evidence/2303/a.json"
  echo "$EV_ROOT/$1"
}
EV_OK=$(ev_wt wt-ev)
echo notes > "$EV_OK/.codex/evidence/b.md"
mkdir -p "$EV_OK/.codex/evidence/2303/venv/bin"; head -c 4096 /dev/zero > "$EV_OK/.codex/evidence/2303/venv/bin/py"
# A declared subdirectory an archive: pattern names a path inside is judged file by file.
EV_NAMED=$(ev_wt wt-evnamed); mkdir -p "$EV_NAMED/.codex/evidence/9/venv"; echo n > "$EV_NAMED/.codex/evidence/9/venv/notes.md"
EV_BIG=$(ev_wt wt-evbig);   head -c 2048 /dev/zero > "$EV_BIG/.codex/evidence/2303/run.log"
EV_KEY=$(ev_wt wt-evkey);   echo k > "$EV_KEY/.codex/evidence/id_rsa"
EV_VKEY=$(ev_wt wt-evvkey); mkdir -p "$EV_VKEY/.codex/evidence/2303/venv"; echo k > "$EV_VKEY/.codex/evidence/2303/venv/.env"
EV_LINK=$(ev_wt wt-evlink); ln -s "$EV_OK/.codex/evidence/b.md" "$EV_LINK/.codex/evidence/l.md"
EV_MANY=$(ev_wt wt-evmany)
mkdir -p "$EV_MANY/.codex/evidence/many"
( cd "$EV_MANY/.codex/evidence/many" && i=0 && while [ $i -lt 1000 ]; do : > "f$i"; i=$((i + 1)); done )
EV_DENY=$(ev_wt wt-evdeny); mkdir -p "$EV_DENY/.codex/evidence/locked"; chmod 000 "$EV_DENY/.codex/evidence/locked"
_wj_ev() {
  CC_WJ_ARCHIVE_DIR="$EV_ROOT/store" CC_WJ_ARCHIVE_MAX_BYTES=1024 PATH="$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$EV_PRIMARY" "$@" 2>&1
}
OUT_EV="$TMPDIR_ROOT/out-archive-walk.txt"
_wj_ev > "$OUT_EV"
expect_yes "a collapsed directory of records an archive: pattern names is REMOVABLE" \
  d_says "$OUT_EV" wt-ev "classification: REMOVABLE"
ev_lists() { d_block "$OUT_EV" wt-ev | grep -F "archive on removal:" | grep -qF -- "$1"; }
ev_lists_both() { ev_lists .codex/evidence/2303/a.json && ev_lists .codex/evidence/b.md; }
expect_yes "and the report names each record inside it" ev_lists_both
expect_no "but not what a plain line declares inside it" ev_lists venv
expect_yes "a record over the limit inside it keeps the worktree, named" \
  d_says "$OUT_EV" wt-evbig ".codex/evidence/2303/run.log (declared archive:, but larger than 1024 bytes)"
expect_yes "a credential-shaped name inside it keeps the worktree" \
  d_says "$OUT_EV" wt-evkey ".codex/evidence/ (declared, but holds a credential-shaped file)"
expect_yes "so does one inside a declared subdirectory" \
  d_says "$OUT_EV" wt-evvkey "!! .codex/evidence/2303/venv/ (declared, but holds a credential-shaped file)"
expect_yes "a declared subdirectory an archive: pattern names a path inside is walked, not discounted" \
  bash -c 'grep -F "archive on removal:" | grep -qF .codex/evidence/9/venv/notes.md' < <(d_block "$OUT_EV" wt-evnamed)
expect_yes "a symlink inside it keeps the worktree" \
  d_says "$OUT_EV" wt-evlink ".codex/evidence/l.md (declared archive:, but not a regular file)"
expect_yes "a directory past the walk's bound keeps the worktree" \
  d_says "$OUT_EV" wt-evmany ".codex/evidence/ (declared archive:, but it holds more than 1000 files)"
if [ -r "$EV_DENY/.codex/evidence/locked" ]; then
  printf 'ok - archive walk: unreadable directory skipped, running as a user who can read it\n'
else
  expect_yes "a walk that fails keeps the worktree" \
    d_says "$OUT_EV" wt-evdeny ".codex/evidence/ (declared archive:, but it could not be walked)"
fi
expect_yes "a report copies nothing from a walked directory" test ! -e "$EV_ROOT/store"
OUT_EVA="$TMPDIR_ROOT/out-archive-walk-apply.txt"
_wj_ev --apply > "$OUT_EVA"
EV_DEST="$(find "$EV_ROOT/store/primary" -mindepth 1 -maxdepth 1 -type d -name 'wt-ev-*' 2>/dev/null)"
expect_yes "--apply copies every record from the walked directory, byte for byte" \
  bash -c '[ "$(cat "$1/.codex/evidence/2303/a.json")" = "proof wt-ev" ] && [ "$(cat "$1/.codex/evidence/b.md")" = notes ]' \
  _ "$EV_DEST"
expect_yes "and nothing a plain line declares" test ! -e "$EV_DEST/.codex/evidence/2303/venv"
expect_yes "then removes the worktree" test ! -e "$EV_OK"
expect_yes "and keeps every worktree the walk refused" \
  bash -c 'for d; do [ -d "$d/.codex/evidence" ] || exit 1; done' _ \
  "$EV_BIG" "$EV_KEY" "$EV_VKEY" "$EV_LINK" "$EV_MANY" "$EV_DENY"
chmod 755 "$EV_DENY/.codex/evidence/locked"

# A plain line as broad as the archive: line - an ancestor of it, the same path, or `<A>/*` -
# never discounts a subdirectory whole: the records inside it would leave uncopied.
BR_ROOT="$TMPDIR_ROOT/archive-broad"
BR_PRIMARY="$BR_ROOT/primary"
mkdir -p "$BR_ROOT"
git init -q --bare "$BR_ROOT/origin.git" -b main
git clone -q "$BR_ROOT/origin.git" "$BR_PRIMARY" 2>/dev/null
brgit() { git -C "$BR_PRIMARY" -c user.email=t@t -c user.name=t "$@"; }
printf 'logs/\nev/\nwide/\n' > "$BR_PRIMARY/.gitignore"
printf 'logs\narchive:logs/keep\nev\narchive:ev\nwide/*\narchive:wide\n' > "$BR_PRIMARY/.worktree-regenerable"
brgit add -A; brgit commit -qm base; brgit push -q origin main
BR_WT="$BR_ROOT/wt-broad"
brgit worktree add -q -b wt-broad "$BR_WT" origin/main 2>/dev/null
mkdir -p "$BR_WT/logs/keep/run1" "$BR_WT/ev/run1" "$BR_WT/wide/run1"
echo r > "$BR_WT/logs/keep/run1/report.md"; echo r > "$BR_WT/ev/run1/report.md"; echo r > "$BR_WT/wide/run1/report.md"
OUT_BR="$TMPDIR_ROOT/out-archive-broad.txt"
CC_WJ_ARCHIVE_DIR="$BR_ROOT/store" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$BR_PRIMARY" > "$OUT_BR" 2>&1
br_lists() { d_block "$OUT_BR" wt-broad | grep -F "archive on removal:" | grep -qF -- "$1"; }
expect_yes "a plain line naming an ancestor of the archive: line leaves its records on the copy list" \
  br_lists logs/keep/run1/report.md
expect_yes "so does a plain line naming the same path" br_lists ev/run1/report.md
expect_yes "and a plain <archive>/* line" br_lists wide/run1/report.md

# ─── Pull requests found by SHA search and by branch ─────────────────────────
# The stub serves one JSON file per endpoint and applies the caller's --jq with real jq,
# so a filter that stops comparing the head, base or close time stops matching here too.
# An endpoint with no file fails, as a network error would.
GHX_ROOT="$(mktemp -d)"; GHX_FIX="$GHX_ROOT/fix"; GHX_STUBS="$GHX_ROOT/bin"
mkdir -p "$GHX_FIX" "$GHX_STUBS"
cat > "$GHX_STUBS/gh" <<'STUB'
#!/usr/bin/env bash
endpoint="" jq="."
while [ $# -gt 0 ]; do
  case "$1" in
    --hostname) shift 2 ;;
    --jq) jq="$2"; shift 2 ;;
    --paginate) shift ;;
    repos/*|search/*) endpoint="$1"; shift ;;
    *) shift ;;
  esac
done
f="$GHX_FIX/$(printf '%s' "$endpoint" | tr '/?&:=+' '______')"
[ -f "$f" ] || exit 1
jq -r "$jq" "$f"
STUB
chmod +x "$GHX_STUBS/gh"
export GHX_FIX
ghx() { printf '%s' "$2" > "$GHX_FIX/$(printf '%s' "$1" | tr '/?&:=+' '______')"; }

GHX_WT="$GHX_ROOT/wt"
git -C "$GHX_ROOT" init -q -b feat/x wt
git -C "$GHX_WT" -c user.email=t@t -c user.name=t commit -q --allow-empty -m head
git -C "$GHX_WT" -c user.email=t@t -c user.name=t commit -q --allow-empty -m merged-on-main
GHX_MERGE="$(git -C "$GHX_WT" rev-parse HEAD)"
git -C "$GHX_WT" update-ref refs/remotes/origin/main "$GHX_MERGE"
git -C "$GHX_WT" reset -q --hard HEAD~1
GHX_HEAD="$(git -C "$GHX_WT" rev-parse HEAD)"
git -C "$GHX_WT" remote add origin https://github.com/acme/demo.git

ghx_landed() { PATH="$GHX_STUBS:$PATH" _CC_WJ_BASE=main _cc_wj_landed_by_pr "$GHX_WT" refs/remotes/origin/main; }
# The legacy cases below change one fixture under a fixed head; the cache is off for them.
export CC_WJ_LANDED_CACHE=0
ghx_closed_is() { [ "$(PATH="$GHX_STUBS:$PATH" _cc_wj_closed_at_head "$GHX_WT")" = "$1" ]; }

# The commit's PR list names only the stacked PR into another branch.
ghx "repos/acme/demo/commits/$GHX_HEAD/pulls" \
  "[{\"number\":2506,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"stack\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"$GHX_HEAD\"}]"
ghx "search/issues?q=repo:acme/demo+is:pr+is:merged+$GHX_HEAD&per_page=20" '{"items":[{"number":2506},{"number":2490}]}'
ghx "repos/acme/demo/pulls/2506" "{\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"stack\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"$GHX_HEAD\"}"
ghx "repos/acme/demo/pulls/2490" "{\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"$GHX_MERGE\"}"
expect_yes "a head merged into a stacked branch, then into the base by another PR, has landed" ghx_landed
ghx "repos/acme/demo/pulls/2490" "{\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"1111111111111111111111111111111111111111\"},\"merge_commit_sha\":\"$GHX_MERGE\"}"
expect_no "a search hit whose head moved past this commit has not landed it" ghx_landed
ghx "repos/acme/demo/pulls/2490" "{\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"2222222222222222222222222222222222222222\"}"
expect_no "a merge commit that is not on the fetched base proves nothing" ghx_landed
# Every other answer would prove it, so only the failed search stands between.
ghx "repos/acme/demo/pulls/2490" "{\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"$GHX_MERGE\"}"
rm -f "$GHX_FIX"/search_*
expect_no "a search that fails keeps the worktree unlanded" ghx_landed
# A head merged nowhere is ordinary unfinished work: no search is spent on it, so even a
# search that would answer yes is never asked.
ghx "search/issues?q=repo:acme/demo+is:pr+is:merged+$GHX_HEAD&per_page=20" '{"items":[{"number":2490}]}'
ghx "repos/acme/demo/commits/$GHX_HEAD/pulls" '[]'
expect_no "a head with no merged PR at all does not spend a search" ghx_landed

# The merged-PR cache: a positive answer is remembered, anything else never is.
LC_CALLS="$GHX_ROOT/calls"; LC_STUBS="$GHX_ROOT/bin-count"; mkdir -p "$LC_STUBS"
cat > "$LC_STUBS/gh" <<'STUB'
#!/usr/bin/env bash
echo call >> "$LC_CALLS"
exec "$GHX_STUBS/gh" "$@"
STUB
chmod +x "$LC_STUBS/gh"; export LC_CALLS GHX_STUBS
lc_calls() { [ -f "$LC_CALLS" ] && wc -l < "$LC_CALLS" | tr -d ' ' || echo 0; }
lc_landed() { PATH="$LC_STUBS:$PATH" _CC_WJ_BASE=main _cc_wj_landed_by_pr "$GHX_WT" refs/remotes/origin/main; }
lc_reset() { rm -f "$LC_CALLS"; rm -rf "$GHX_ROOT/state"; }
lc_merged() { ghx "repos/acme/demo/commits/$GHX_HEAD/pulls" \
  "[{\"number\":2490,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_HEAD\"},\"merge_commit_sha\":\"$GHX_MERGE\"}]"; }
LC_PREV_STATE="$CC_WJ_STATE_DIR"
export CC_WJ_STATE_DIR="$GHX_ROOT/state"
CC_WJ_LANDED_CACHE=1
lc_merged; lc_reset
lc_landed; lc_first=$?; c1="$(lc_calls)"; lc_landed; lc_second=$?; c2="$(lc_calls)"
expect_yes "cache: a landed answer is returned live, then from the cache" test "$lc_first$lc_second" = 00
expect_yes "cache: the second landed answer makes no gh call" test "$c1" -gt 0 -a "$c2" = "$c1"
ghx "repos/acme/demo/commits/$GHX_HEAD/pulls" '[]'; lc_reset
lc_landed; c1="$(lc_calls)"; lc_landed; c2="$(lc_calls)"
expect_yes "cache: a not-landed answer is never cached, gh is asked again" test "$c1" -gt 0 -a "$c2" -gt "$c1"
expect_no "cache: and nothing is written for it" sh -c 'ls "$1"/landed-pr-cache/* 2>/dev/null | grep -q .' _ "$GHX_ROOT/state"
lc_merged; lc_reset
CC_WJ_LANDED_CACHE=0 lc_landed; c1="$(lc_calls)"; CC_WJ_LANDED_CACHE=0 lc_landed; c2="$(lc_calls)"
expect_yes "cache: CC_WJ_LANDED_CACHE=0 asks gh every time" test "$c1" -gt 0 -a "$c2" -eq $((c1 * 2))
expect_no "cache: CC_WJ_LANDED_CACHE=0 writes nothing" test -d "$GHX_ROOT/state/landed-pr-cache"
lc_reset; mkdir -p "$GHX_ROOT/state"; : > "$GHX_ROOT/state/landed-pr-cache"
lc_landed; lc_u=$?; c1="$(lc_calls)"; lc_landed; c2="$(lc_calls)"
expect_yes "cache: an unwritable cache dir still returns the live verdict" test "$lc_u" = 0 -a "$c1" -gt 0 -a "$c2" -gt "$c1"
lc_reset; lc_landed; mkdir -p "$GHX_ROOT/state/landed-pr-cache"
for f in "$GHX_ROOT"/state/landed-pr-cache/*; do echo garbage > "$f"; done
rm -f "$LC_CALLS"; lc_landed; lc_g=$?
expect_yes "cache: a corrupt entry falls through to gh" test "$lc_g" = 0 -a "$(lc_calls)" -gt 0
# A hit still checks the merge commit against the fetched base: one that is not on it
# (the base was force-pushed past the merge) keeps the tree, with no gh call.
lc_merged; lc_reset; lc_landed
for f in "$GHX_ROOT"/state/landed-pr-cache/*; do
  { head -n 1 "$f"; echo 2222222222222222222222222222222222222222; } > "$f.new" && mv "$f.new" "$f"
done
rm -f "$LC_CALLS"; lc_landed; lc_n=$?
expect_yes "cache: a cached merge commit not on the fetched base is not landed, from the cache" test "$lc_n" = 1 -a "$(lc_calls)" = 0
# A cached line that is not a full commit id (a branch name resolves locally) is a miss.
lc_reset; lc_landed
for f in "$GHX_ROOT"/state/landed-pr-cache/*; do
  { head -n 1 "$f"; echo main; } > "$f.new" && mv "$f.new" "$f"
done
rm -f "$LC_CALLS"; lc_landed
expect_yes "cache: a cached line that is not a full commit id is asked of gh again" test "$(lc_calls)" -gt 0
# The legacy fixtures after this section rewrite merged-PR facts under one head too: cache stays off.
lc_reset; CC_WJ_LANDED_CACHE=0
export CC_WJ_STATE_DIR="$LC_PREV_STATE"

# Closed unmerged at this HEAD, long enough ago, with nothing open.
ghx_iso() { date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
GHX_OLD="$(ghx_iso $(( $(date +%s) - 20 * 86400 )))"
GHX_NEW="$(ghx_iso $(( $(date +%s) - 2 * 86400 )))"
ghx_closed_fix() { ghx "repos/acme/demo/pulls?head=acme:feat/x&state=closed&per_page=100" "$1"; }
ghx "repos/acme/demo/pulls?head=acme:feat/x&state=open&per_page=100" '[]'
ghx_closed_fix "[{\"number\":5,\"merged_at\":null,\"head\":{\"sha\":\"$GHX_HEAD\"},\"closed_at\":\"$GHX_OLD\"}]"
expect_yes "a PR closed unmerged at this HEAD 20 days ago is abandoned" ghx_closed_is yes
ghx_closed_fix "[{\"number\":5,\"merged_at\":null,\"head\":{\"sha\":\"$GHX_HEAD\"},\"closed_at\":\"$GHX_NEW\"}]"
expect_yes "one closed two days ago is not, yet" ghx_closed_is no
ghx_closed_fix "[{\"number\":5,\"merged_at\":null,\"head\":{\"sha\":\"1111111111111111111111111111111111111111\"},\"closed_at\":\"$GHX_OLD\"}]"
expect_yes "a closed PR at another head says nothing about this commit" ghx_closed_is no
ghx_closed_fix "[{\"number\":5,\"merged_at\":\"2026-09-01T00:00:00Z\",\"head\":{\"sha\":\"$GHX_HEAD\"},\"closed_at\":\"$GHX_OLD\"}]"
expect_yes "a merged PR is not a closed one" ghx_closed_is no
ghx_closed_fix "[{\"number\":5,\"merged_at\":null,\"head\":{\"sha\":\"$GHX_HEAD\"},\"closed_at\":\"$GHX_OLD\"}]"
ghx "repos/acme/demo/pulls?head=acme:feat/x&state=open&per_page=100" '[{"number":6}]'
expect_yes "an open PR for the branch keeps it" ghx_closed_is no
rm -f "$GHX_FIX"/*state_open*
expect_yes "an open-PR query that fails keeps it" ghx_closed_is no
ghx "repos/acme/demo/pulls?head=acme:feat/x&state=open&per_page=100" '[]'
git -C "$GHX_WT" checkout -q --detach
expect_yes "a detached HEAD is never abandoned this way" ghx_closed_is no
git -C "$GHX_WT" checkout -q feat/x
ghx_closed_fix "[{\"number\":5,\"merged_at\":null,\"head\":{\"sha\":\"$GHX_HEAD\"},\"closed_at\":\"$GHX_OLD\"}]"
for d in 0 abc 99999; do
  expect_yes "CC_WJ_CLOSED_PR_DAYS=$d is refused, so nothing is abandoned" \
    env CC_WJ_CLOSED_PR_DAYS=$d bash -c 'source "$1"; PATH="$2:$PATH" _cc_wj_closed_at_head "$3" | grep -qx no' _ "$WJ" "$GHX_STUBS" "$GHX_WT"
done
expect_yes "CC_WJ_CLOSED_PR_DAYS=08 reads as eight days, not an error" \
  env CC_WJ_CLOSED_PR_DAYS=08 bash -c 'source "$1"; PATH="$2:$PATH" _cc_wj_closed_at_head "$3" | grep -qx yes' _ "$WJ" "$GHX_STUBS" "$GHX_WT"
# A checkout one push behind its own branch, whose pushed head merged: behind_merged.
GHX_UP="$(git -C "$GHX_WT" commit-tree -p "$GHX_HEAD" -m pushed-after "$(git -C "$GHX_WT" rev-parse "$GHX_HEAD^{tree}")")"
git -C "$GHX_WT" update-ref refs/remotes/origin/feat/x "$GHX_UP"
ghx_behind() { PATH="$GHX_STUBS:$PATH" _CC_WJ_BASE=main _cc_wj_behind_merged "$GHX_WT" refs/remotes/origin/main; }
ghx "repos/acme/demo/commits/$GHX_UP/pulls" \
  "[{\"number\":3000,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_UP\"},\"merge_commit_sha\":\"$GHX_MERGE\"}]"
expect_yes "a checkout behind its own pushed head, which merged, has landed" ghx_behind
ghx "repos/acme/demo/commits/$GHX_UP/pulls" '[]'
expect_no "its pushed head merged nowhere: not landed" ghx_behind
ghx "repos/acme/demo/commits/$GHX_UP/pulls" \
  "[{\"number\":3000,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_UP\"},\"merge_commit_sha\":\"$GHX_MERGE\"}]"
git -C "$GHX_WT" update-ref refs/remotes/origin/feat/x "$GHX_HEAD"
expect_no "a checkout level with its pushed head is not asked again" ghx_behind
GHX_SIDE="$(git -C "$GHX_WT" commit-tree -m unrelated "$(git -C "$GHX_WT" rev-parse "$GHX_HEAD^{tree}")")"
git -C "$GHX_WT" update-ref refs/remotes/origin/feat/x "$GHX_SIDE"
ghx "repos/acme/demo/commits/$GHX_SIDE/pulls" \
  "[{\"number\":3001,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_SIDE\"},\"merge_commit_sha\":\"$GHX_MERGE\"}]"
expect_no "a pushed head that does not contain the checkout proves nothing" ghx_behind
git -C "$GHX_WT" update-ref -d refs/remotes/origin/feat/x
expect_no "no pushed head: not asked" ghx_behind
# Wired into _cc_wj_landed: a checkout neither on the base nor landed by content, whose
# pushed head merged, answers pr. Its own HEAD has no PR fixture, so only this path says so.
git -C "$GHX_WT" checkout -q -b feat/y "$GHX_HEAD" 2>/dev/null
echo y > "$GHX_WT/y.txt"; git -C "$GHX_WT" add y.txt
git -C "$GHX_WT" -c user.email=t@t -c user.name=t commit -qm "add y"
GHX_Y_UP="$(git -C "$GHX_WT" commit-tree -p HEAD -m pushed "$(git -C "$GHX_WT" rev-parse "HEAD^{tree}")")"
git -C "$GHX_WT" update-ref refs/remotes/origin/feat/y "$GHX_Y_UP"
ghx "repos/acme/demo/commits/$GHX_Y_UP/pulls" \
  "[{\"number\":3002,\"merged_at\":\"2026-09-23T00:00:00Z\",\"base\":{\"ref\":\"main\"},\"head\":{\"sha\":\"$GHX_Y_UP\"},\"merge_commit_sha\":\"$GHX_MERGE\"}]"
expect_yes "_cc_wj_landed answers pr for a checkout behind its merged pushed head" \
  test "$(PATH="$GHX_STUBS:$PATH" _CC_WJ_BASE=main _CC_WJ_BASE_OK=1 _cc_wj_landed "$GHX_WT")" = pr
git -C "$GHX_WT" update-ref -d refs/remotes/origin/feat/y
expect_yes "and no without it" \
  test "$(PATH="$GHX_STUBS:$PATH" _CC_WJ_BASE=main _CC_WJ_BASE_OK=1 _cc_wj_landed "$GHX_WT")" = no
rm -rf "$GHX_ROOT"

# ─── An operation in progress, and the pin a detached removal leaves ──────────
INP_TMP="$(mktemp -d)"
git -C "$INP_TMP" init -q -b main 2>/dev/null
git -C "$INP_TMP" -c user.email=t@t -c user.name=t commit -q --allow-empty -m a 2>/dev/null
expect_yes "a worktree with nothing in progress has no git keep" test -z "$(_cc_wj_git_keep "$INP_TMP")"
for marker in rebase-merge BISECT_LOG MERGE_HEAD; do
  mkdir -p "$INP_TMP/.git/x" && { [ "$marker" = rebase-merge ] && mkdir "$INP_TMP/.git/$marker" || : > "$INP_TMP/.git/$marker"; }
  expect_yes "a worktree with $marker in its git dir is kept as in-progress" \
    test "$(_cc_wj_git_keep "$INP_TMP")" = in-progress
  rm -rf "${INP_TMP:?}/.git/$marker"
done
expect_no "a pin refuses something that is not a SHA" _cc_wj_pin_detached "$INP_TMP" "HEAD"
INP_HEAD="$(git -C "$INP_TMP" rev-parse HEAD)"
CC_WJ_LOG="$INP_TMP/log" _cc_wj_pin_detached "$INP_TMP" "$INP_HEAD"
expect_yes "a pin writes refs/cc-reaper/detached/<sha>" \
  test "$(git -C "$INP_TMP" rev-parse --verify --quiet "refs/cc-reaper/detached/$INP_HEAD")" = "$INP_HEAD"
rm -rf "$INP_TMP"

# End to end, last because it removes the landed fixture's worktrees: the contained
# detached HEAD goes and is pinned; the loose one, which nothing contains, stays.
OUT_LA="$TMPDIR_ROOT/out-landed-apply.txt"
_wj_idle --repo "$L_PRIMARY" --apply > "$OUT_LA"
expect_no "--apply removes a detached HEAD a branch contains" test -d "$L_ROOT/wt-squash-detached-ref"
expect_yes "after pinning it under refs/cc-reaper/detached/" \
  test "$(lgit rev-parse --verify --quiet "refs/cc-reaper/detached/$SQUASH_HEAD")" = "$SQUASH_HEAD"
expect_yes "and keeps a detached HEAD nothing contains" test -d "$L_ROOT/wt-squash-detached"
expect_no "a detached HEAD on the base needs no pin" \
  sh -c "git -C '$L_PRIMARY' for-each-ref refs/cc-reaper/detached | grep -qv '$SQUASH_HEAD'"

# ─── Disk pressure tier ──────────────────────────────────────────────────────
# Under CC_WJ_PRESSURE_FREE_GB free, the idle window and the session lease shorten; every
# other gate stays. 99999 GB is always pressure, 1 GB never is on a test host.
expect_yes "pressure: below the floor names the free space" \
  bash -c 'source "$1"; _cc_wj_free_kb() { echo 1048576; }; CC_WJ_PRESSURE_FREE_GB=100 _cc_wj_disk_pressure | grep -q "free 1.0GiB < 100GB"' _ "$WJ"
expect_no "pressure: at or above the floor is none" \
  bash -c 'source "$1"; _cc_wj_free_kb() { echo $((100 * 1048576)); }; CC_WJ_PRESSURE_FREE_GB=100 _cc_wj_disk_pressure' _ "$WJ"
for bad in off 0 x 123456; do
  expect_no "pressure: a floor of '$bad' is none" \
    bash -c 'source "$1"; _cc_wj_free_kb() { echo 1; }; CC_WJ_PRESSURE_FREE_GB="$2" _cc_wj_disk_pressure' _ "$WJ" "$bad"
done
expect_no "pressure: an unreadable free figure is none" \
  bash -c 'source "$1"; _cc_wj_free_kb() { echo; }; CC_WJ_PRESSURE_FREE_GB=100 _cc_wj_disk_pressure' _ "$WJ"

P_ROOT="$TMPDIR_ROOT/pressure"; mkdir -p "$P_ROOT"
git init -q --bare "$P_ROOT/origin.git" -b main
git clone -q "$P_ROOT/origin.git" "$P_ROOT/primary" 2>/dev/null
pgit() { git -C "$P_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$P_ROOT/primary/README"; pgit add README; pgit commit -qm base; pgit push -q origin main
pgit worktree add -q "$P_ROOT/wt-landed" -b landed origin/main 2>/dev/null
pgit worktree add -q "$P_ROOT/wt-unlanded" -b unlanded origin/main 2>/dev/null
printf 'node_modules/\n' > "$P_ROOT/wt-unlanded/.gitignore"
pgit -C "$P_ROOT/wt-unlanded" add .gitignore; pgit -C "$P_ROOT/wt-unlanded" commit -qm caches
mkdir -p "$P_ROOT/wt-unlanded/node_modules/pkg"; echo p > "$P_ROOT/wt-unlanded/node_modules/pkg/index.js"

OUT_P_NONE="$TMPDIR_ROOT/out-pressure-none.txt"
CC_WJ_IDLE_HOURS=6 CC_WJ_PRESSURE_FREE_GB=1 _wj_idle --repo "$P_ROOT/primary" > "$OUT_P_NONE"
expect_yes "pressure: without it, a landed tree touched just now waits out the idle window" \
  file_after "$OUT_P_NONE" "wt-landed" 2 "KEEP(recent-activity)"
OUT_P="$TMPDIR_ROOT/out-pressure.txt"
CC_WJ_IDLE_HOURS=6 CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_PRESSURE_IDLE_HOURS=0 \
  _wj_idle --repo "$P_ROOT/primary" > "$OUT_P"
expect_yes "pressure: the run says so, with the windows it used" \
  file_has "$OUT_P" "disk pressure (free "
expect_yes "pressure: under it, the pressure idle window applies" \
  file_after "$OUT_P" "wt-landed" 2 "REMOVABLE"
expect_yes "pressure: an unlanded tree is still kept" \
  file_after "$OUT_P" "wt-unlanded" 2 "KEEP(unlanded)"
OUT_P_MIN="$TMPDIR_ROOT/out-pressure-min.txt"
CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_PRESSURE_IDLE_HOURS=6 \
  _wj_idle --repo "$P_ROOT/primary" > "$OUT_P_MIN"
expect_yes "pressure: never lengthens a window" \
  file_after "$OUT_P_MIN" "wt-landed" 2 "REMOVABLE"
expect_no "pressure: a malformed pressure window fails the run" \
  env CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_PRESSURE_IDLE_HOURS=x PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$P_ROOT/primary" --apply
expect_yes "and removed nothing" test -d "$P_ROOT/wt-landed"

# A scheduled apply under pressure also trims the caches of what it kept, and only in the
# repositories it was given.
P2_ROOT="$TMPDIR_ROOT/pressure-other"; mkdir -p "$P2_ROOT"
git init -q --bare "$P2_ROOT/origin.git" -b main
git clone -q "$P2_ROOT/origin.git" "$P2_ROOT/primary" 2>/dev/null
p2git() { git -C "$P2_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$P2_ROOT/primary/README"; p2git add README; p2git commit -qm base; p2git push -q origin main
p2git worktree add -q "$P2_ROOT/wt-other" -b other origin/main 2>/dev/null
printf 'node_modules/\n' > "$P2_ROOT/wt-other/.gitignore"
p2git -C "$P2_ROOT/wt-other" add .gitignore; p2git -C "$P2_ROOT/wt-other" commit -qm caches
mkdir -p "$P2_ROOT/wt-other/node_modules/pkg"; echo p > "$P2_ROOT/wt-other/node_modules/pkg/index.js"
P_HOME="$TMPDIR_ROOT/pressure-home"; mkdir -p "$P_HOME/.cc-reaper/logs"
HOME="$P_HOME" CC_WJ_SCHEDULE_APPLY=1 CC_WJ_PRESSURE_FREE_GB=1 CC_WJ_IDLE_HOURS=6 PATH="$STUBS_IDLE:$PATH" \
  bash "$WJ" --scheduled --repo "$P_ROOT/primary" > "$TMPDIR_ROOT/out-pressure-sched-none.txt" 2>&1
expect_yes "pressure: no scheduled trim without it" test -d "$P_ROOT/wt-unlanded/node_modules"
expect_yes "pressure: nor the 6h idle window shortened" test -d "$P_ROOT/wt-landed"
HOME="$P_HOME" CC_WJ_SCHEDULE_APPLY=1 CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_IDLE_HOURS=6 PATH="$STUBS_IDLE:$PATH" \
  bash "$WJ" --scheduled --repo "$P_ROOT/primary" > "$TMPDIR_ROOT/out-pressure-sched-recent.txt" 2>&1
expect_yes "pressure: a tree touched within the pressure idle window keeps its caches" \
  test -d "$P_ROOT/wt-unlanded/node_modules"
OUT_P_SCHED="$TMPDIR_ROOT/out-pressure-sched.txt"
HOME="$P_HOME" CC_WJ_SCHEDULE_APPLY=1 CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_PRESSURE_IDLE_HOURS=0 CC_WJ_IDLE_HOURS=6 \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --scheduled --repo "$P_ROOT/primary" > "$OUT_P_SCHED" 2>&1
expect_yes "pressure: the scheduled sweep removes the landed tree" test ! -d "$P_ROOT/wt-landed"
expect_no "pressure: and trims the kept tree's node_modules" test -e "$P_ROOT/wt-unlanded/node_modules"
expect_yes "pressure: keeping the tree" test -f "$P_ROOT/wt-unlanded/.gitignore"
expect_yes "pressure: and its branch" git -C "$P_ROOT/primary" show-ref --verify --quiet refs/heads/unlanded
expect_yes "pressure: the trim stayed in the repository it was given" \
  test -d "$P2_ROOT/wt-other/node_modules"
# Removal runs before the trim. Trimming first bumps the worktree's own mtime, so the
# removal that followed in the same run kept a landed tree as recently active.
PL_ROOT="$TMPDIR_ROOT/pressure-landed-cache"; mkdir -p "$PL_ROOT"
git init -q --bare "$PL_ROOT/origin.git" -b main
git clone -q "$PL_ROOT/origin.git" "$PL_ROOT/primary" 2>/dev/null
plgit() { git -C "$PL_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
printf 'node_modules/\n' > "$PL_ROOT/primary/.gitignore"; plgit add .gitignore; plgit commit -qm base; plgit push -q origin main
plgit worktree add -q "$PL_ROOT/wt-cached" -b cached origin/main 2>/dev/null
mkdir -p "$PL_ROOT/wt-cached/node_modules/pkg"; echo p > "$PL_ROOT/wt-cached/node_modules/pkg/index.js"
age_tree "$PL_ROOT/wt-cached"
HOME="$P_HOME" CC_WJ_SCHEDULE_APPLY=1 CC_WJ_PRESSURE_FREE_GB=99999 CC_WJ_PRESSURE_IDLE_HOURS=1 CC_WJ_IDLE_HOURS=6 \
  PATH="$STUBS_IDLE:$PATH" bash "$WJ" --scheduled --repo "$PL_ROOT/primary" > "$TMPDIR_ROOT/out-pressure-landed-cache.txt" 2>&1
expect_no "pressure: a landed idle tree with a cache is removed in the same scheduled run" \
  test -d "$PL_ROOT/wt-cached"

# ─── A bounded sweep ─────────────────────────────────────────────────────────
#
# Each lsof call takes 1.2 s, so the inventory scan alone outlasts a 1 s budget: every
# apply run examines exactly one worktree, the progress floor, and yields on the next.

BUDGET_STUBS="$TMPDIR_ROOT/stubs-budget"; mkdir -p "$BUDGET_STUBS"
cat > "$BUDGET_STUBS/lsof" <<STUB
#!/usr/bin/env bash
sleep 1.2
exec "$STUBS_IDLE/lsof" "\$@"
STUB
chmod +x "$BUDGET_STUBS/lsof"
# Every touch is logged, so the lock heartbeat is visible after the lock is gone.
TOUCH_LOG="$TMPDIR_ROOT/touch.log"
REAL_TOUCH=$(command -v touch)
cat > "$BUDGET_STUBS/touch" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$TOUCH_LOG"
exec "$REAL_TOUCH" "\$@"
STUB
chmod +x "$BUDGET_STUBS/touch"

B_ROOT="$TMPDIR_ROOT/budget"; mkdir -p "$B_ROOT"
B_STATE="$TMPDIR_ROOT/budget-state"
git init -q --bare "$B_ROOT/origin.git" -b main
git clone -q "$B_ROOT/origin.git" "$B_ROOT/primary" 2>/dev/null
bgit() { git -C "$B_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$B_ROOT/primary/README"; bgit add README; bgit commit -qm base; bgit push -q origin main
# Unlanded, so every run keeps all four and each run's order stays visible.
for n in a b c d; do
  bgit worktree add -q "$B_ROOT/wt-$n" -b "keep-$n" origin/main 2>/dev/null
  echo "$n" > "$B_ROOT/wt-$n/$n"; bgit -C "$B_ROOT/wt-$n" add "$n"; bgit -C "$B_ROOT/wt-$n" commit -qm "$n"
done
B_LOCK="$(git -C "$B_ROOT/primary" rev-parse --path-format=absolute --git-common-dir)/cc-reaper-worktree-janitor.lock"

run_budget() {
  CC_WJ_STATE_DIR="$B_STATE" CC_WJ_SWEEP_BUDGET_SECONDS="${BUDGET:-1}" \
    PATH="$BUDGET_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --repo "$B_ROOT/primary" "$@" 2>&1
}
# The worktrees a run examined, by name, in order: "a b".
examined() { sed -n 's|^  WORKTREE  .*/wt-\(.*\)$|\1|p' "$1" | paste -sd' ' -; }

OUT_B_REPORT="$TMPDIR_ROOT/out-budget-report.txt"
run_budget > "$OUT_B_REPORT"
expect_yes "budget: a report-only run is not bounded" test "$(examined "$OUT_B_REPORT")" = "a b c d"
expect_no "budget: a report-only run writes no cursor" \
  bash -c 'ls "$1" 2>/dev/null | grep -q cursor' _ "$B_STATE"

for want in a b c d a; do
  OUT_B="$TMPDIR_ROOT/out-budget-$want.txt"
  B_RC=0
  run_budget --apply > "$OUT_B" || B_RC=$?
  expect_yes "budget: the next apply run resumes after the last examined, examining $want" \
    test "$(examined "$OUT_B")" = "$want"
  expect_yes "budget: a run that yielded on budget exits 0 ($want)" test "$B_RC" -eq 0
  expect_yes "budget: and released the lock ($want)" test ! -e "$B_LOCK"
done
expect_yes "budget: the yield is said with its budget, elapsed time and unexamined count" \
  grep -q 'budget exhausted: budget=1s elapsed=[0-9]*s unexamined=3' "$OUT_B"
expect_yes "budget: and logged" grep -q 'budget exhausted: budget=1s elapsed=[0-9]*s unexamined=3' "$CC_WJ_LOG"
expect_yes "budget: unexamined worktrees are kept" \
  bash -c 'for n in a b c d; do [ -d "$1/wt-$n" ] || exit 1; done' _ "$B_ROOT"

chmod 000 "$B_STATE"/*cursor*
OUT_B_UNREAD="$TMPDIR_ROOT/out-budget-unreadable.txt"
B_RC=0; run_budget --apply > "$OUT_B_UNREAD" || B_RC=$?
chmod 644 "$B_STATE"/*cursor* 2>/dev/null
expect_yes "budget: an unreadable cursor starts from the beginning" \
  test "$(examined "$OUT_B_UNREAD")" = "a"
expect_yes "budget: and fails nothing" test "$B_RC" -eq 0

: > "$TOUCH_LOG"
OUT_B_ALL="$TMPDIR_ROOT/out-budget-unbounded.txt"
BUDGET=0 run_budget --apply > "$OUT_B_ALL"
expect_yes "budget: 0 is unbounded, and wraps from the cursor" test "$(examined "$OUT_B_ALL")" = "b c d a"
expect_no "budget: an unbounded run never yields" file_has "$OUT_B_ALL" "budget exhausted"
expect_yes "budget: the lock is refreshed at every worktree boundary" \
  test "$(grep -cxF -- "-c $B_LOCK" "$TOUCH_LOG")" -ge 4
expect_no "budget: a malformed budget fails the run" \
  env CC_WJ_SWEEP_BUDGET_SECONDS=x PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$B_ROOT/primary" --apply

# The status of a worktree (`git status --ignored`, seconds a tree at load) is read when the
# sweep examines it, inside the budget. Read for every worktree before the first was judged,
# it took 2.3 hours on 2026-10-29 and every apply run examined one tree and removed none.
STATUS_LOG="$TMPDIR_ROOT/status-reads.log"; : > "$STATUS_LOG"
STATUS_STUBS="$TMPDIR_ROOT/stubs-status"; mkdir -p "$STATUS_STUBS"
cat > "$STATUS_STUBS/git" <<STUB
#!/usr/bin/env bash
case " \$* " in *" status --porcelain --ignored "*) printf '%s\n' "\$*" >> "$STATUS_LOG" ;; esac
exec "$(command -v git)" "\$@"
STUB
chmod +x "$STATUS_STUBS/git"
OUT_B_LAZY="$TMPDIR_ROOT/out-budget-lazy.txt"
CC_WJ_STATE_DIR="$B_STATE" CC_WJ_SWEEP_BUDGET_SECONDS=1 \
  PATH="$STATUS_STUBS:$BUDGET_STUBS:$STUBS_IDLE:$PATH" bash "$WJ" --repo "$B_ROOT/primary" --apply > "$OUT_B_LAZY" 2>&1
# That tree (a commit of its own, changed just now) is kept as unlanded before its status is read
# at all (stima-api#13464): an unlanded tree is removed only once idle for the abandoned window.
expect_yes "budget: a run that examined one worktree read no status of the three it did not examine, nor of that one" \
  test "$(examined "$OUT_B_LAZY" | wc -w | tr -d ' '):$(wc -l < "$STATUS_LOG" | tr -d ' ')" = "1:0"
expect_yes "budget: and kept it as unlanded before its status read" \
  bash -c 'b="$(grep -A3 "^  WORKTREE  " "$1")"; printf "%s\n" "$b" | grep -q " dirty=- " &&
    printf "%s\n" "$b" | grep -q "classification: KEEP(unlanded)$" &&
    printf "%s\n" "$b" | grep -q "kept before the status and holder reads: "' _ "$OUT_B_LAZY"

# One applying sweep on the host: a live holder of the state directory's sweep lock means
# this run ends before any scan, with status 0, and removes nothing.
SW_ROOT="$TMPDIR_ROOT/sweep-lock"; mkdir -p "$SW_ROOT"
SW_STATE="$TMPDIR_ROOT/sweep-lock-state"; mkdir -p "$SW_STATE"
git init -q --bare "$SW_ROOT/origin.git" -b main
git clone -q "$SW_ROOT/origin.git" "$SW_ROOT/primary" 2>/dev/null
swgit() { git -C "$SW_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$SW_ROOT/primary/README"; swgit add README; swgit commit -qm base; swgit push -q origin main
swgit worktree add -q "$SW_ROOT/wt-landed" -b landed origin/main 2>/dev/null
# A run given --repo takes the lock for exactly those repositories.
SW_LOCK="$SW_STATE/worktree-janitor-sweep-$(printf ' %s' "$SW_ROOT/primary" | cksum | cut -d' ' -f1).lock"
SW_ALL_LOCK="$SW_STATE/worktree-janitor-sweep.lock"
SW_LSOF_LOG="$TMPDIR_ROOT/sweep-lock-lsof.log"; : > "$SW_LSOF_LOG"
SW_STUBS="$TMPDIR_ROOT/stubs-sweep-lock"; mkdir -p "$SW_STUBS"
cat > "$SW_STUBS/lsof" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$SW_LSOF_LOG"
exec "$STUBS_IDLE/lsof" "\$@"
STUB
chmod +x "$SW_STUBS/lsof"
bash -c 'exec -a worktree-janitor-sweep-holder sleep 30' &
SW_HOLDER=$!
sleep 0.3
mkdir -p "$SW_LOCK"; echo "$SW_HOLDER" > "$SW_LOCK/pid"; ps -o command= -p "$SW_HOLDER" > "$SW_LOCK/cmd"
OUT_SW="$TMPDIR_ROOT/out-sweep-lock.txt"
SW_RC=0
CC_WJ_STATE_DIR="$SW_STATE" PATH="$SW_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$SW_ROOT/primary" --apply > "$OUT_SW" 2>&1 || SW_RC=$?
expect_yes "sweep lock: a run that deferred to a live applying sweep exits 0" test "$SW_RC" -eq 0
expect_yes "sweep lock: says so, and removes nothing" \
  bash -c 'grep -q "holds .*worktree-janitor-sweep-[0-9]*.lock; deferred to it and removed nothing on this host" "$1" && [ -d "$2" ]' \
    _ "$OUT_SW" "$SW_ROOT/wt-landed"
expect_yes "sweep lock: and deferred before the machine-wide process scan" test ! -s "$SW_LSOF_LOG"
OUT_SW_SCHED="$TMPDIR_ROOT/out-sweep-lock-scheduled.txt"
SW_SRC=0
CC_WJ_STATE_DIR="$SW_STATE" CC_WJ_SCHEDULE_APPLY=1 PATH="$SW_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --scheduled --repo "$SW_ROOT/primary" > "$OUT_SW_SCHED" 2>&1 || SW_SRC=$?
expect_yes "sweep lock: the scheduled applying run defers the same way, ending its record with status=0" \
  bash -c '[ "$2" -eq 0 ] && grep -q "deferred to it and removed nothing on this host" "$1" &&
    grep -q "scheduled sweep ended .* status=0" "$1" && [ -d "$3" ] && [ ! -s "$4" ]' \
    _ "$OUT_SW_SCHED" "$SW_SRC" "$SW_ROOT/wt-landed" "$SW_LSOF_LOG"
expect_yes "sweep lock: a report run is not held by it" \
  bash -c 'CC_WJ_STATE_DIR="$1" PATH="$2" bash "$3" --repo "$4" | grep -q "classification: REMOVABLE"' \
    _ "$SW_STATE" "$SW_STUBS:$STUBS_IDLE:$PATH" "$WJ" "$SW_ROOT/primary"
kill "$SW_HOLDER" 2>/dev/null; wait "$SW_HOLDER" 2>/dev/null
# The holder above is dead now; its lock is taken over and the sweep removes, then releases it.
# (A live sweep over every repository would stop this run: stima-api#13464, pinned in
# tests/worktree-janitor-sweep-lock-first.sh; the all-repository lock is left alone here.)
OUT_SW2="$TMPDIR_ROOT/out-sweep-lock2.txt"
CC_WJ_STATE_DIR="$SW_STATE" PATH="$SW_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$SW_ROOT/primary" --apply > "$OUT_SW2" 2>&1
expect_no "sweep lock: a dead holder's lock is taken over and the sweep removes" test -d "$SW_ROOT/wt-landed"
expect_no "sweep lock: and released afterwards" test -e "$SW_LOCK"
expect_no "sweep lock: and the all-repository lock is not made" test -e "$SW_ALL_LOCK"

# Removal is not starved by a slow scan. Four landed worktrees and a 1 s budget that the
# 1.2 s lsof stub always outruns, so the run examines exactly one: the progress floor. Each
# `git status --ignored` is logged. Read for all four before the first was judged (41-58 s a
# tree at load on 2026-10-29), the scan was outside the budget and spent it before any tree
# was removed; read when a worktree is examined, the work done is bounded by the budget: one
# tree scanned, that tree removed, the other three never scanned and kept for the next run.
# Counts, not wall-clock thresholds, so a loaded host cannot move the result.
SV_ROOT="$TMPDIR_ROOT/slow-scan"; mkdir -p "$SV_ROOT"
SV_STATE="$TMPDIR_ROOT/slow-scan-state"
SV_READS="$TMPDIR_ROOT/slow-scan-reads.log"; : > "$SV_READS"
git init -q --bare "$SV_ROOT/origin.git" -b main
git clone -q "$SV_ROOT/origin.git" "$SV_ROOT/primary" 2>/dev/null
svgit() { git -C "$SV_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$SV_ROOT/primary/README"; svgit add README; svgit commit -qm base; svgit push -q origin main
for n in 1 2 3 4; do svgit worktree add -q "$SV_ROOT/wt-$n" -b "slow-$n" origin/main 2>/dev/null; done
SV_STUBS="$TMPDIR_ROOT/stubs-slow-scan"; mkdir -p "$SV_STUBS"
cat > "$SV_STUBS/git" <<STUB
#!/usr/bin/env bash
case " \$* " in *" status --porcelain --ignored "*) printf '%s\n' "\$PWD \$*" >> "$SV_READS" ;; esac
exec "$(command -v git)" "\$@"
STUB
chmod +x "$SV_STUBS/git"
OUT_SV="$TMPDIR_ROOT/out-slow-scan.txt"
SV_RC=0
CC_WJ_STATE_DIR="$SV_STATE" CC_WJ_SWEEP_BUDGET_SECONDS=1 PATH="$SV_STUBS:$BUDGET_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$SV_ROOT/primary" --apply > "$OUT_SV" 2>&1 || SV_RC=$?
SV_LEFT=0; for n in 1 2 3 4; do [ -d "$SV_ROOT/wt-$n" ] && SV_LEFT=$((SV_LEFT + 1)); done
expect_yes "slow scan: a scan that runs out of budget has removed the tree it examined" \
  test "$(examined "$OUT_SV" | wc -w | tr -d ' '):$SV_LEFT" = "1:3"
expect_yes "slow scan: and read the status of that one tree only, not of all four first" \
  test "$(sed -n 's/.* -C \([^ ]*\) status .*/\1/p' "$SV_READS" | sed 's|.*/||' | sort -u | paste -sd' ' -)" = "wt-1"
expect_yes "slow scan: yielding on the budget for the other three, exiting 0" \
  bash -c 'grep -q "budget exhausted: .* unexamined=3" "$1" && [ "$2" -eq 0 ]' _ "$OUT_SV" "$SV_RC"
expect_yes "slow scan: the removed tree's branch is kept, and so are the others" \
  bash -c 'for n in 1 2 3 4; do git -C "$1" rev-parse --verify -q "refs/heads/slow-$n" >/dev/null || exit 1; done' _ "$SV_ROOT/primary"

# The removal phase: past its budget it removes none of the worktrees left, and a session
# sweep started afterwards takes the lock instead of deferring.
BR_ROOT="$TMPDIR_ROOT/budget-removal"; mkdir -p "$BR_ROOT"
git init -q --bare "$BR_ROOT/origin.git" -b main
git clone -q "$BR_ROOT/origin.git" "$BR_ROOT/primary" 2>/dev/null
brgit() { git -C "$BR_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$BR_ROOT/primary/README"; brgit add README; brgit commit -qm base; brgit push -q origin main
for n in 1 2 3; do brgit worktree add -q "$BR_ROOT/wt-$n" -b "landed-$n" origin/main 2>/dev/null; done
BR_LOCK="$(git -C "$BR_ROOT/primary" rev-parse --path-format=absolute --git-common-dir)/cc-reaper-worktree-janitor.lock"
OUT_BR="$TMPDIR_ROOT/out-budget-removal.txt"
BR_RC=0
CC_WJ_STATE_DIR="$B_STATE" CC_WJ_SWEEP_BUDGET_SECONDS=1 PATH="$BUDGET_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$BR_ROOT/primary" --apply > "$OUT_BR" 2>&1 || BR_RC=$?
expect_yes "budget: the removal phase finishes the worktree it started" test ! -d "$BR_ROOT/wt-1"
expect_yes "budget: and removes none of those left" test -d "$BR_ROOT/wt-2" -a -d "$BR_ROOT/wt-3"
expect_yes "budget: counting them" grep -q 'budget exhausted: .* unexamined=2' "$OUT_BR"
expect_yes "budget: exiting 0" test "$BR_RC" -eq 0
expect_yes "budget: with the lock released" test ! -e "$BR_LOCK"
BR_SLOG="$TMPDIR_ROOT/budget-session.log"
printf '{"session_id":"x","cwd":"%s"}\n' "$BR_ROOT/primary" |
  CC_WJ_STATE_DIR="$B_STATE" CC_WJ_SESSION_APPLY=1 CC_WJ_SESSION_LOG="$BR_SLOG" \
  CLAUDE_PROJECT_DIR="$BR_ROOT/primary" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --session
S_LOG="$BR_SLOG" wait_session_end 1
expect_no "budget: a session sweep after the yield does not defer" file_has "$BR_SLOG" "deferred to it"
expect_yes "budget: it resumes after the removed worktree" \
  test "$(examined "$BR_SLOG")" = "2 3"
expect_yes "budget: and removes what the yield left" test ! -d "$BR_ROOT/wt-2" -a ! -d "$BR_ROOT/wt-3"

# Repositories rotate too: a first repository that exhausts the budget every run must not
# keep the others from ever being examined. r1 has two worktrees, r2 and r3 one each.
RR_ROOT="$TMPDIR_ROOT/budget-repos"; mkdir -p "$RR_ROOT"
RR_STATE="$TMPDIR_ROOT/budget-repos-state"
for r in r1 r2 r3; do
  git init -q --bare "$RR_ROOT/$r.git" -b main
  git clone -q "$RR_ROOT/$r.git" "$RR_ROOT/$r" 2>/dev/null
  echo x > "$RR_ROOT/$r/README"
  git -C "$RR_ROOT/$r" -c user.email=t@t -c user.name=t add README
  git -C "$RR_ROOT/$r" -c user.email=t@t -c user.name=t commit -qm base
  git -C "$RR_ROOT/$r" push -q origin main
  for w in w1 w2; do
    [ "$r" = r1 ] || [ "$w" = w1 ] || continue
    git -C "$RR_ROOT/$r" worktree add -q "$RR_ROOT/$r-$w" -b "keep-$w" origin/main 2>/dev/null
    echo "$w" > "$RR_ROOT/$r-$w/$w"
    git -C "$RR_ROOT/$r-$w" -c user.email=t@t -c user.name=t add "$w"
    git -C "$RR_ROOT/$r-$w" -c user.email=t@t -c user.name=t commit -qm "$w"
  done
done
run_repos() {
  CC_WJ_STATE_DIR="$RR_STATE" CC_WJ_SWEEP_BUDGET_SECONDS=1 PATH="$BUDGET_STUBS:$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$RR_ROOT/r1" --repo "$RR_ROOT/r2" --repo "$RR_ROOT/r3" "$@" 2>&1
}
examined_rw() { sed -n 's|^  WORKTREE  .*/\(r[0-9]-w[0-9]\)$|\1|p' "$1" | paste -sd' ' -; }
OUT_RR="$TMPDIR_ROOT/out-budget-repos.txt"
run_repos > "$OUT_RR"
expect_yes "repos: a report-only run sweeps every repository" test "$(examined_rw "$OUT_RR")" = "r1-w1 r1-w2 r2-w1 r3-w1"
expect_no "repos: and writes no repository cursor" \
  bash -c 'ls "$1" 2>/dev/null | grep -q repo-cursor' _ "$RR_STATE"
for want in r1-w1 r2-w1 r3-w1 r1-w2; do
  run_repos --apply > "$OUT_RR"
  expect_yes "repos: the next run starts with the repository after the one the budget ran out in ($want)" \
    test "$(examined_rw "$OUT_RR")" = "$want"
done
chmod 000 "$RR_STATE"/repo-cursor-*
RR_RC=0; run_repos --apply > "$OUT_RR" || RR_RC=$?
chmod 644 "$RR_STATE"/repo-cursor-* 2>/dev/null
expect_yes "repos: an unreadable repository cursor starts with the first repository" \
  bash -c 'case "$1" in r1-*) exit 0 ;; esac; exit 1' _ "$(examined_rw "$OUT_RR")"
expect_yes "repos: and fails nothing" test "$RR_RC" -eq 0

# The budget runs out while q2 is still being fetched, before any of its worktrees was
# examined: the cursor names q1, the last repository with progress, so q2 goes first next.
RQ_ROOT="$TMPDIR_ROOT/budget-prep"; mkdir -p "$RQ_ROOT"
RQ_STATE="$TMPDIR_ROOT/budget-prep-state"
for r in q1 q2 q3; do
  git init -q --bare "$RQ_ROOT/$r.git" -b main
  git clone -q "$RQ_ROOT/$r.git" "$RQ_ROOT/$r" 2>/dev/null
  echo x > "$RQ_ROOT/$r/README"
  git -C "$RQ_ROOT/$r" -c user.email=t@t -c user.name=t add README
  git -C "$RQ_ROOT/$r" -c user.email=t@t -c user.name=t commit -qm base
  git -C "$RQ_ROOT/$r" push -q origin main
  git -C "$RQ_ROOT/$r" worktree add -q "$RQ_ROOT/$r-w1" -b keep origin/main 2>/dev/null
  echo w > "$RQ_ROOT/$r-w1/w"
  git -C "$RQ_ROOT/$r-w1" -c user.email=t@t -c user.name=t add w
  git -C "$RQ_ROOT/$r-w1" -c user.email=t@t -c user.name=t commit -qm w
done
RQ_STUBS="$TMPDIR_ROOT/stubs-budget-prep"; mkdir -p "$RQ_STUBS"
cat > "$RQ_STUBS/git" <<STUB
#!/usr/bin/env bash
case " \$* " in *" fetch "*) case "\$*" in *"$RQ_ROOT/q2"*) sleep 12 ;; esac ;; esac
exec "$(command -v git)" "\$@"
STUB
chmod +x "$RQ_STUBS/git"
run_prep() {
  CC_WJ_STATE_DIR="$RQ_STATE" CC_WJ_SWEEP_BUDGET_SECONDS=10 PATH="$RQ_STUBS:$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$RQ_ROOT/q1" --repo "$RQ_ROOT/q2" --repo "$RQ_ROOT/q3" --apply 2>&1
}
examined_q() { sed -n 's|^  WORKTREE  .*/\(q[0-9]-w1\)$|\1|p' "$1" | paste -sd' ' -; }
OUT_RQ="$TMPDIR_ROOT/out-budget-prep.txt"
run_prep > "$OUT_RQ"
expect_yes "repos: the budget ran out during the second repository's fetch" \
  bash -c '[ "$(sed -n "s|^  WORKTREE  .*/\(q[0-9]-w1\)$|\1|p" "$1" | paste -sd" " -)" = q1-w1 ] &&
           grep -q "budget exhausted" "$1"' _ "$OUT_RQ"
run_prep > "$OUT_RQ"
expect_yes "repos: the next run starts with the repository still being prepared" \
  bash -c 'case "$1" in q2-w1*) exit 0 ;; esac; exit 1' _ "$(examined_q "$OUT_RQ")"

# ─── Scan timeouts and one retry ─────────────────────────────────────────────

RETRY_STUBS="$TMPDIR_ROOT/stubs-retry"; mkdir -p "$RETRY_STUBS"
LSOF_CALLS="$TMPDIR_ROOT/lsof-calls"
export LSOF_CALLS
# The first LSOF_SLOW_CALLS invocations outlast a 1 s bound; every call is logged.
cat > "$RETRY_STUBS/lsof" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "\$LSOF_CALLS"
[ "\$(wc -l < "\$LSOF_CALLS")" -le "\${LSOF_SLOW_CALLS:-0}" ] && sleep 3
exec "$STUBS_IDLE/lsof" "\$@"
STUB
chmod +x "$RETRY_STUBS/lsof"
RETRY_SCAN="$TMPDIR_ROOT/retry-scan"; mkdir -p "$RETRY_SCAN"

expect_yes "scan timeouts default to 120 s for lsof and 30 s for the lock registry" \
  bash -c 'source "$1" >/dev/null 2>&1; unset CC_WJ_LSOF_TIMEOUT_SECONDS CC_WJ_LOCK_SCAN_TIMEOUT_SECONDS
           [ "$(_cc_wj_lsof_timeout_seconds)" = 120 ] && [ "$(_cc_wj_lock_scan_timeout_seconds)" = 30 ]' _ "$WJ"
holder_scan_with_slow() { # <slow calls>
  : > "$LSOF_CALLS"
  LSOF_SLOW_CALLS="$1" CC_WJ_LSOF_TIMEOUT_SECONDS=1 PATH="$RETRY_STUBS:$PATH" \
    bash -c 'source "$1" >/dev/null 2>&1; _cc_wj_scan_holders "$2"' _ "$WJ" "$RETRY_SCAN"
}
expect_yes "a holder scan that times out once succeeds on its retry" holder_scan_with_slow 1
expect_yes "  after exactly one retry" test "$(wc -l < "$LSOF_CALLS" | tr -d ' ')" -eq 3
expect_no "a holder scan whose retry also times out fails" holder_scan_with_slow 99
expect_yes "  after exactly two attempts" test "$(wc -l < "$LSOF_CALLS" | tr -d ' ')" -eq 2

RETRY_LOCKS="$TMPDIR_ROOT/retry-codex-locks"; mkdir -p "$RETRY_LOCKS"
lock_scan_with_slow() { # <slow calls>
  : > "$LSOF_CALLS"
  LSOF_SLOW_CALLS="$1" CC_WJ_LOCK_SCAN_TIMEOUT_SECONDS=1 CC_WJ_CODEX_LOCKS="$RETRY_LOCKS" \
    PATH="$RETRY_STUBS:$PATH" bash -c 'source "$1" >/dev/null 2>&1; _cc_wj_scan_codex_sessions' _ "$WJ"
}
expect_yes "a lock registry scan that times out once succeeds on its retry" lock_scan_with_slow 1
expect_no "a lock registry scan whose retry also times out fails" lock_scan_with_slow 99
expect_yes "  after exactly two attempts" test "$(wc -l < "$LSOF_CALLS" | tr -d ' ')" -eq 2

RT_ROOT="$TMPDIR_ROOT/retry"; mkdir -p "$RT_ROOT"
git init -q --bare "$RT_ROOT/origin.git" -b main
git clone -q "$RT_ROOT/origin.git" "$RT_ROOT/primary" 2>/dev/null
rtgit() { git -C "$RT_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$RT_ROOT/primary/README"; rtgit add README; rtgit commit -qm base; rtgit push -q origin main
rtgit worktree add -q "$RT_ROOT/wt-landed" -b landed origin/main 2>/dev/null
: > "$LSOF_CALLS"
OUT_RT_FAIL="$TMPDIR_ROOT/out-retry-fail.txt"
LSOF_SLOW_CALLS=99 CC_WJ_LSOF_TIMEOUT_SECONDS=1 PATH="$RETRY_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$RT_ROOT/primary" --apply > "$OUT_RT_FAIL" 2>&1
expect_yes "both attempts timing out keeps every worktree" test -d "$RT_ROOT/wt-landed"
expect_yes "  as a failed process scan" file_has "$OUT_RT_FAIL" "the process scan failed"
: > "$LSOF_CALLS"
OUT_RT_OK="$TMPDIR_ROOT/out-retry-ok.txt"
LSOF_SLOW_CALLS=1 CC_WJ_LSOF_TIMEOUT_SECONDS=1 PATH="$RETRY_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$RT_ROOT/primary" --apply > "$OUT_RT_OK" 2>&1
expect_no "a sweep proceeds with the retry's snapshot" test -d "$RT_ROOT/wt-landed"
for knob in CC_WJ_LSOF_TIMEOUT_SECONDS CC_WJ_LOCK_SCAN_TIMEOUT_SECONDS CC_WJ_RECHECK_FRESH_SECONDS; do
  expect_no "a malformed $knob fails the run" \
    env "$knob=x" PATH="$STUBS_IDLE:$PATH" bash "$WJ" --repo "$RT_ROOT/primary" --apply
done

# ─── Trim reuses a fresh snapshot within one worktree ───────────────────────

TF_ROOT="$TMPDIR_ROOT/trim-fresh"; mkdir -p "$TF_ROOT"
git init -q --bare "$TF_ROOT/origin.git" -b main
git clone -q "$TF_ROOT/origin.git" "$TF_ROOT/primary" 2>/dev/null
tfgit() { git -C "$TF_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$TF_ROOT/primary/README"; tfgit add README; tfgit commit -qm base; tfgit push -q origin main
tfgit worktree add -q "$TF_ROOT/wt" -b trim-fresh origin/main 2>/dev/null
TF_WT="$TF_ROOT/wt"
printf 'node_modules/\n.next/\n' > "$TF_WT/.gitignore"; tfgit -C "$TF_WT" add .gitignore; tfgit -C "$TF_WT" commit -qm caches
tf_caches() { mkdir -p "$TF_WT/node_modules/p" "$TF_WT/.next/c"; echo 1 > "$TF_WT/node_modules/p/i.js"; echo 1 > "$TF_WT/.next/c/d"; }
# Holder scans in a trim run: the inventory's, then one per rescan before a directory.
tf_trim_scans() { # [fresh seconds]
  tf_caches; : > "$LSOF_CALLS"
  env ${1:+CC_WJ_RECHECK_FRESH_SECONDS="$1"} PATH="$RETRY_STUBS:$STUBS_IDLE:$PATH" \
    bash "$WJ" --repo "$TF_ROOT/primary" --trim-regenerable --apply > "$TMPDIR_ROOT/out-trim-fresh.txt" 2>&1
  grep -c -- '-d cwd' "$LSOF_CALLS"
}
expect_yes "trim: a later directory reuses a snapshot younger than CC_WJ_RECHECK_FRESH_SECONDS" \
  test "$(tf_trim_scans)" -eq 2
expect_yes "  and both directories are trimmed" test ! -e "$TF_WT/node_modules" -a ! -e "$TF_WT/.next"
expect_yes "trim: a snapshot as old as the window is rescanned before a later directory" \
  test "$(tf_trim_scans 0)" -eq 3
# The stale case still keeps the remaining directory when a holder appears on the rescan.
TF_STUBS="$TMPDIR_ROOT/stubs-trim-fresh"; mkdir -p "$TF_STUBS"
cat > "$TF_STUBS/lsof" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "\$LSOF_CALLS"
if [ "\$(grep -c -- '-d cwd' "\$LSOF_CALLS")" -ge 3 ]; then
  case " \$* " in *" -d cwd "*) printf 'p1\nn/\np9\nn%s\n' "$(phys "$TF_WT")"; exit 0 ;; esac
fi
exec "$STUBS_IDLE/lsof" "\$@"
STUB
chmod +x "$TF_STUBS/lsof"
tf_caches; : > "$LSOF_CALLS"
OUT_TF_RACE="$TMPDIR_ROOT/out-trim-fresh-race.txt"
CC_WJ_RECHECK_FRESH_SECONDS=0 PATH="$TF_STUBS:$STUBS_IDLE:$PATH" \
  bash "$WJ" --repo "$TF_ROOT/primary" --trim-regenerable --apply > "$OUT_TF_RACE" 2>&1
expect_yes "trim: a holder found by the rescan keeps the remaining directory" \
  bash -c '[ -e "$1/node_modules" ] || [ -e "$1/.next" ]' _ "$TF_WT"
expect_yes "  and says why" file_has "$OUT_TF_RACE" "→ kept: "

# ─── A launchd job's script is a holder no process scan can see ─────────────
#
# tech.stima.event-gateway-feed ran a script from a reclaimed worktree every minute and was
# between runs, so lsof showed nothing: the checkout went, and the job exited 2 for 16 hours.
# A plist that names a path under a worktree keeps that worktree.

LD_ROOT="$TMPDIR_ROOT/launchd"; LD_AGENTS="$LD_ROOT/agents"; mkdir -p "$LD_AGENTS"
git init -q --bare "$LD_ROOT/origin.git" -b main
git clone -q "$LD_ROOT/origin.git" "$LD_ROOT/primary" 2>/dev/null
ldgit() { git -C "$LD_ROOT/primary" -c user.email=t@t -c user.name=t "$@"; }
echo x > "$LD_ROOT/primary/README"; ldgit add README; ldgit commit -qm base; ldgit push -q origin main
for n in 1 10 ref wd late plain; do ldgit worktree add -q "$LD_ROOT/wt-$n" -b "ld-$n" origin/main 2>/dev/null; done
ld_plist() { # <file> <label> <extra keys xml> <program arguments, one per line>
  { printf '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0">\n<dict>\n'
    printf '<key>Label</key><string>%s</string>\n' "$2"
    printf '%s\n' "$3"
    if [ -n "${4:-}" ]; then
      printf '<key>ProgramArguments</key><array>\n'
      printf '%s\n' "$4" | while IFS= read -r a; do printf '<string>%s</string>\n' "$a"; done
      printf '</array>\n'
    fi
    printf '</dict>\n</plist>\n'; } > "$1"
}
ld_report() { PATH="$STUBS_IDLE:$PATH" CC_WJ_LAUNCHAGENTS_DIRS="$LD_AGENTS" bash "$WJ" --repo "$LD_ROOT/primary" "$@" 2>&1; }
ld_block() { awk -v w="$2" '/^  WORKTREE/ { on = (substr($0, length($0) - length(w) + 1) == w) } on' "$1"; }

if command -v plutil >/dev/null 2>&1; then
  ld_plist "$LD_AGENTS/ref.plist" test.ref '' "/usr/bin/python3
$LD_ROOT/wt-ref/ops/feed.py
--config
$LD_ROOT/wt-ref/ops/rules.yaml"
  ld_plist "$LD_AGENTS/near.plist" test.near '' "/bin/echo
$LD_ROOT/wt-10/x"
  ld_plist "$LD_AGENTS/wd.plist" test.wd "<key>WorkingDirectory</key><string>$LD_ROOT/wt-wd</string>" "/bin/echo"
  echo 'print(1)' > "$LD_ROOT/script-ok.py"
  ld_plist "$LD_AGENTS/ok.plist" test.ok '' "/usr/bin/python3
$LD_ROOT/script-ok.py"
  ld_plist "$LD_AGENTS/envgone.plist" test.env '' "/usr/bin/env
python3
$LD_ROOT/env-gone.py"
  ld_plist "$LD_AGENTS/missing.plist" test.missing '' "/usr/bin/python3
$LD_ROOT/not-a-worktree/gone.py"
  # A disabled plist is not a job.
  ld_plist "$LD_AGENTS/plain.plist.disabled-20261008" test.plain '' "/bin/echo
$LD_ROOT/wt-plain/x"
  printf 'this is not a property list\n' > "$LD_AGENTS/broken.plist"

  OUT_LD_BAD="$TMPDIR_ROOT/out-ld-bad.txt"
  ld_report > "$OUT_LD_BAD"
  expect_yes "launchd: an unparseable plist keeps even an unreferenced worktree" \
    bash -c 'awk -v w=wt-plain "/^  WORKTREE/ { on = (substr(\$0, length(\$0) - length(w) + 1) == w) } on" "$1" | grep -q "classification: KEEP(launchd-scan-unknown)"' _ "$OUT_LD_BAD"
  expect_yes "launchd: and says which plist it could not read" file_has "$OUT_LD_BAD" "broken.plist"
  ld_report --apply > /dev/null
  expect_yes "launchd: an --apply with an unparseable plist removes nothing" \
    bash -c 'for n in 1 10 ref wd late plain; do [ -d "$1/wt-$n" ] || exit 1; done' _ "$LD_ROOT"
  rm -f "$LD_AGENTS/broken.plist"

  OUT_LD="$TMPDIR_ROOT/out-ld.txt"
  ld_report > "$OUT_LD"
  ld_block "$OUT_LD" wt-ref > "$TMPDIR_ROOT/b-ld-ref"
  ld_block "$OUT_LD" wt-10 > "$TMPDIR_ROOT/b-ld-10"
  ld_block "$OUT_LD" wt-1 > "$TMPDIR_ROOT/b-ld-1"
  ld_block "$OUT_LD" wt-wd > "$TMPDIR_ROOT/b-ld-wd"
  ld_block "$OUT_LD" wt-plain > "$TMPDIR_ROOT/b-ld-plain"
  expect_yes "launchd: a ProgramArguments path under a worktree keeps it, naming the job" \
    file_has "$TMPDIR_ROOT/b-ld-ref" "classification: KEEP(launchd-target:test.ref)"
  expect_yes "launchd: wt-10 is kept by a job that names it" \
    file_has "$TMPDIR_ROOT/b-ld-10" "classification: KEEP(launchd-target:test.near)"
  expect_yes "launchd: a path under wt-10 does not keep wt-1" \
    file_has "$TMPDIR_ROOT/b-ld-1" "classification: REMOVABLE"
  expect_yes "launchd: a WorkingDirectory keeps its worktree" \
    file_has "$TMPDIR_ROOT/b-ld-wd" "classification: KEEP(launchd-target:test.wd)"
  expect_yes "launchd: a disabled plist keeps nothing, so an unreferenced worktree is REMOVABLE as before" \
    file_has "$TMPDIR_ROOT/b-ld-plain" "classification: REMOVABLE"
  expect_yes "launchd: a plist whose program does not exist is reported, not acted on" \
    file_has "$OUT_LD" "launchd-missing-program:test.missing $LD_ROOT/not-a-worktree/gone.py"
  expect_yes "launchd: a script that exists is not reported" \
    bash -c '! grep -q "launchd-missing-program:test.ok\|launchd-missing-program:test.near" "$1"' _ "$OUT_LD"
  expect_yes "launchd: the script behind /usr/bin/env python3 is checked too" \
    file_has "$OUT_LD" "launchd-missing-program:test.env $LD_ROOT/env-gone.py"
  expect_yes "launchd: the script of an interpreter is checked, so a missing one is reported" \
    file_has "$OUT_LD" "launchd-missing-program:test.ref $LD_ROOT/wt-ref/ops/feed.py"
  expect_yes "launchd: a report removed nothing and left the plist alone" \
    bash -c '[ -f "$1/missing.plist" ] && [ -d "$2/wt-1" ]' _ "$LD_AGENTS" "$LD_ROOT"

  # The scan is taken again right before the removal: a job installed meanwhile still keeps it.
  # The holder scans are the run's (1), the removal of wt-1 (2) and the removal of wt-late (3),
  # in path order; the plist appears with the third, after wt-late was judged removable. A scan
  # younger than CC_WJ_RECHECK_FRESH_SECONDS is reused for the next candidate, so this run asks for
  # a rescan before every removal with a window of 0 (the default window: worktree-janitor-throughput.sh).
  LD_STUBS="$TMPDIR_ROOT/stubs-launchd"; mkdir -p "$LD_STUBS"; LD_CALLS="$TMPDIR_ROOT/ld-lsof-calls"; : > "$LD_CALLS"
  cat > "$LD_STUBS/lsof" <<STUB
#!/usr/bin/env bash
printf '%s\\n' "\$*" >> "$LD_CALLS"
if [ "\$(grep -c -- '-d cwd' "$LD_CALLS")" -ge 3 ]; then
  cat > "$LD_AGENTS/late.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>Label</key><string>test.late</string>
<key>ProgramArguments</key><array><string>/bin/echo</string><string>$LD_ROOT/wt-late/x</string></array></dict></plist>
PL
fi
exec "$STUBS_IDLE/lsof" "\$@"
STUB
  chmod +x "$LD_STUBS/lsof"
  OUT_LD_APPLY="$TMPDIR_ROOT/out-ld-apply.txt"
  PATH="$LD_STUBS:$STUBS_IDLE:$PATH" CC_WJ_LAUNCHAGENTS_DIRS="$LD_AGENTS" CC_WJ_RECHECK_FRESH_SECONDS=0 \
    bash "$WJ" --repo "$LD_ROOT/primary" --apply > "$OUT_LD_APPLY" 2>&1
  expect_no "launchd: --apply removes an unreferenced worktree" test -d "$LD_ROOT/wt-plain"
  expect_no "launchd: --apply removes wt-1, which only a wt-10 reference could have kept" test -d "$LD_ROOT/wt-1"
  expect_yes "launchd: --apply keeps every referenced worktree" \
    bash -c 'for n in 10 ref wd; do [ -d "$1/wt-$n" ] || exit 1; done' _ "$LD_ROOT"
  expect_yes "launchd: a job installed after the first scan still keeps its worktree at removal" \
    test -d "$LD_ROOT/wt-late"
  expect_yes "launchd: and the run says the job appeared before removal" \
    file_has "$OUT_LD_APPLY" "launchd job test.late"

  # The same scan reads the way a shell reads a command line: a path inside quotes, after a
  # `;`, in parentheses, written under $HOME, or on a later line of a string still keeps its
  # worktree. Each case is a worktree only that one plist names.
  LD2_AGENTS="$LD_ROOT/agents2"; mkdir -p "$LD2_AGENTS"
  LD_HOME="$LD_ROOT/home"; LD_UHOME="$LD_ROOT/uhome"
  for n in q1 q2 q4 q5 q9 ml; do ldgit worktree add -q "$LD_ROOT/wt-$n" -b "ld-$n" origin/main 2>/dev/null; done
  for n in h1 h2 h3 h4 h5 h6; do ldgit worktree add -q "$LD_HOME/wt-$n" -b "ld-$n" origin/main 2>/dev/null; done
  for n in u1 u2; do ldgit worktree add -q "$LD_UHOME/wt-$n" -b "ld-$n" origin/main 2>/dev/null; done
  ld_raw() { # <file> <label> <extra keys> <ProgramArguments strings, verbatim xml>
    printf '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0">\n<dict>\n<key>Label</key>\n<string>%s</string>\n%s\n<key>ProgramArguments</key>\n<array>\n%s\n</array>\n</dict>\n</plist>\n' "$2" "$3" "$4" > "$1"
  }
  ld_raw "$LD2_AGENTS/q1.plist" test.q1 '' "<string>/bin/sh</string>
<string>-c</string>
<string>exec \"$LD_ROOT/wt-q1/run.sh\" &gt;&gt;/tmp/x.log</string>"
  ld_raw "$LD2_AGENTS/q2.plist" test.q2 '' "<string>/bin/sh</string>
<string>-c</string>
<string>exec '$LD_ROOT/wt-q2/run.sh'</string>"
  ld_raw "$LD2_AGENTS/q3.plist" test.q3 '' "<string>/bin/sh</string>
<string>-c</string>
<string>exec \"\$HOME/wt-h1/run.sh\"</string>"
  ld_raw "$LD2_AGENTS/q4.plist" test.q4 '' "<string>/bin/sh</string>
<string>-c</string>
<string>cd $LD_ROOT/wt-q4;./run.sh</string>"
  ld_raw "$LD2_AGENTS/q5.plist" test.q5 '' "<string>/bin/sh</string>
<string>-c</string>
<string>($LD_ROOT/wt-q5/run.sh)</string>"
  ld_raw "$LD2_AGENTS/ml.plist" test.ml '' "<string>/bin/bash</string>
<string>-c</string>
<string>set -e
cd /
$LD_ROOT/wt-ml/run.sh</string>"
  ld_raw "$LD2_AGENTS/q6.plist" test.q6 '' "<string>/bin/sh</string>
<string>-c</string>
<string>a=1 &amp;&amp; \${HOME}/wt-h2/run.sh | cat</string>"
  ld_raw "$LD2_AGENTS/q7.plist" test.q7 '' "<string>/bin/sh</string>
<string>-c</string>
<string>~/wt-h3/run.sh &lt;/dev/null</string>"
  # The home variable inside its own quotes, the common way to write it.
  ld_raw "$LD2_AGENTS/q10.plist" test.q10 '' "<string>/bin/sh</string>
<string>-c</string>
<string>exec \"\$HOME\"/wt-h5/run.sh</string>"
  ld_raw "$LD2_AGENTS/q11.plist" test.q11 '' "<string>/bin/sh</string>
<string>-c</string>
<string>cd \"\${HOME}\"/wt-h6 &amp;&amp; ./run.sh</string>"
  # A bare home (`cd ~/`, `$HOME/` as a directory) names no worktree, and must not stall the scan.
  ld_raw "$LD2_AGENTS/q12.plist" test.q12 '<key>WorkingDirectory</key>
<string>$HOME/</string>' "<string>/bin/sh</string>
<string>-c</string>
<string>cd ~/ ; ./x</string>"
  # With a UserName, $HOME is that user's home (dscl), not the janitor's.
  ld_raw "$LD2_AGENTS/u.plist" test.u '<key>UserName</key>
<string>ldtester</string>' "<string>/bin/sh</string>
<string>-c</string>
<string>\$HOME/wt-u1/run.sh; \$HOME/wt-h4/run.sh</string>"
  # wt-q9 is named by no job; only a longer name that starts with it is.
  ld_raw "$LD2_AGENTS/q9.plist" test.q9 '' "<string>/bin/echo</string>
<string>not-a-path
$LD_ROOT/wt-q9x/run.sh</string>"
  LD3_STUBS="$TMPDIR_ROOT/stubs-launchd-dscl"; mkdir -p "$LD3_STUBS"
  cat > "$LD3_STUBS/dscl" <<STUB
#!/usr/bin/env bash
if [ "\$*" = ". -read /Users/ldtester NFSHomeDirectory" ]; then
  printf 'NFSHomeDirectory: %s\\n' "$LD_UHOME"; exit 0
fi
exit 56
STUB
  chmod +x "$LD3_STUBS/dscl"
  OUT_LD2="$TMPDIR_ROOT/out-ld2.txt"
  # A scan that never ends is a failure, not a hang of the suite: 120 s is far above a real run.
  HOME="$LD_HOME" PATH="$LD3_STUBS:$STUBS_IDLE:$PATH" CC_WJ_LAUNCHAGENTS_DIRS="$LD2_AGENTS" \
    perl -e 'alarm shift; exec @ARGV' 120 bash "$WJ" --repo "$LD_ROOT/primary" > "$OUT_LD2" 2>&1
  ld_kept() { ld_block "$OUT_LD2" "$1" | grep -q "classification: KEEP(launchd-target:$2)"; }
  ld_removable() { ld_block "$OUT_LD2" "$1" | grep -q "classification: REMOVABLE"; }
  expect_yes "launchd: a double-quoted path in a shell string keeps its worktree" ld_kept wt-q1 test.q1
  expect_yes "launchd: a single-quoted path in a shell string keeps its worktree" ld_kept wt-q2 test.q2
  expect_yes "launchd: a \$HOME path in a shell string keeps its worktree" ld_kept wt-h1 test.q3
  expect_yes "launchd: a path after cd and ; keeps its worktree" ld_kept wt-q4 test.q4
  expect_yes "launchd: a path in parentheses keeps its worktree" ld_kept wt-q5 test.q5
  expect_yes "launchd: a path on the third line of a string keeps its worktree" ld_kept wt-ml test.ml
  expect_yes "launchd: \${HOME} after && and before | keeps its worktree" ld_kept wt-h2 test.q6
  expect_yes "launchd: ~/ before a < redirect keeps its worktree" ld_kept wt-h3 test.q7
  expect_yes "launchd: a bare ~/ or \$HOME/ in a plist does not stall the scan" ld_kept wt-q1 test.q1
  expect_yes "launchd: a quoted \"\$HOME\"/ path keeps its worktree" ld_kept wt-h5 test.q10
  expect_yes "launchd: a quoted \"\${HOME}\"/ path after cd keeps its worktree" ld_kept wt-h6 test.q11
  expect_yes "launchd: with a UserName, \$HOME is that user's home" ld_kept wt-u1 test.u
  expect_yes "launchd: and then not the janitor's own home" ld_removable wt-h4
  expect_yes "launchd: a longer name that starts with a worktree's does not keep it" ld_removable wt-q9
  expect_yes "launchd: an unreferenced worktree under the user's home stays REMOVABLE" ld_removable wt-u2
else
  printf 'ok - launchd: skipped, plutil is not available on this host\n'
fi

# ─── Final result ─────────────────────────────────────────────────────────────

if [ "$failures" -gt 0 ]; then
  printf "%d test failure(s)\n" "$failures"
  exit 1
fi

printf "worktree-janitor: all tests passed\n"
