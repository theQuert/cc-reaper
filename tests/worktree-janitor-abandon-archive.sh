#!/usr/bin/env bash
# worktree-janitor: the abandon-archive rule (stima-api#12756).
#   A tree kept as KEEP(unlanded) or KEEP(unrebuildable=N) has no expiry of its own, so an abandoned one
#   stays forever as if it were live work. It becomes reclaimable when ALL of these hold: no process holds
#   it, no live session maps to it, nothing in it (commit time, file times)
#   is newer than CC_WJ_ABANDON_DAYS (default 7), it is not deny-listed, and nothing else the janitor
#   asks of a removal (launchd job, inbound link, git operation in progress) keeps it. Before the removal
#   everything a command cannot rebuild is archived to <CC_WJ_ARCHIVE_DIR>/<repo>/<tree>-<UTC>.<random>/:
#   commits.bundle (commits no remote ref holds), tracked.diff, untracked.tar, ignored.tar. The archive is
#   verified first; any failure keeps the tree. Only the worktree goes, never the branch.
#   Rollout: the rule is on probation. By default (shadow) it logs `WOULD-ARCHIVE-RECLAIM <path> reason=...
#   idle_days=... archive_bytes=...` and decides nothing; naming `abandon-archive` in CC_WJ_PROMOTED_RULES
#   (or CC_WJ_NEW_RULES_MODE=auto) lets it decide.
# Fixtures are real git repositories in a temp dir; lsof is a stub. Every guard is then removed from a copy
# of the janitor and the matching tree must turn removable: a mutant that survives checks nothing.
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
live_pid=""
[ -n "${WJ_KEEP_TMP:-}" ] || trap 'kill $live_pid 2>/dev/null; rm -rf "$T"' EXIT
[ -z "${WJ_KEEP_TMP:-}" ] || echo "# kept: $T"
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_AUTHOR_DATE GIT_COMMITTER_DATE
G() { git -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

# Seconds-since-epoch of <days> ago, and the touch(1) stamp for it.
ago_epoch() { python3 -c 'import sys, time; print(int(time.time() - 86400 * float(sys.argv[1])))' "$1"; }
ago_stamp() { python3 -c 'import sys, time; print(time.strftime("%Y%m%d%H%M", time.localtime(time.time() - 86400 * float(sys.argv[1]))))' "$1"; }

G init -q --bare "$T/origin.git" -b main
G clone -q "$T/origin.git" "$T/primary" 2>/dev/null
printf 'node_modules\n*.db\n.env\n' > "$T/primary/.gitignore"
echo init > "$T/primary/README.md"
G -C "$T/primary" add README.md .gitignore
G -C "$T/primary" commit -qm init
G -C "$T/primary" push -q origin main
G -C "$T/primary" fetch -q origin 2>/dev/null
PRIMARY="$T/primary"

mkwt() { G -C "$PRIMARY" worktree add -q -b "$1" "$T/wt-$1" main; }
# A commit on the tree's branch, <age days> old (author and committer date).
commit() { # <name> <file> <age days>
  local when; when="@$(ago_epoch "$3") +0000"
  echo "work $2" > "$T/wt-$1/$2"
  G -C "$T/wt-$1" add "$2"
  GIT_AUTHOR_DATE="$when" GIT_COMMITTER_DATE="$when" G -C "$T/wt-$1" commit -qm "work $2"
}
# Every file, directory and git file of the tree last touched <age days> ago.
age() { # <name> <days>
  local wt="$T/wt-$1" gd stamp; stamp="$(ago_stamp "$2")"
  gd="$(git -C "$wt" rev-parse --absolute-git-dir)"
  find "$wt" "$gd" -exec touch -h -t "$stamp" {} +
}
# An abandoned tree: two unpushed commits, a tracked edit, an untracked file and an ignored one.
dirty() { # <name> <ignored bytes>
  commit "$1" one.txt 30; commit "$1" two.txt 30
  echo "edited by hand" >> "$T/wt-$1/README.md"
  echo "scratch notes" > "$T/wt-$1/notes.txt"
  mkdir -p "$T/wt-$1/docs"; echo "doc" > "$T/wt-$1/docs/plan.md"
  head -c "$2" /dev/zero | tr '\0' x > "$T/wt-$1/stray.db"
}

mkwt ab-old;        dirty ab-old 200; age ab-old 30
mkwt ab-clean;      commit ab-clean one.txt 30; age ab-clean 30
mkwt ab-recent;     dirty ab-recent 200; age ab-recent 30; echo fresh > "$T/wt-ab-recent/fresh.txt"
mkwt ab-newcommit;  commit ab-newcommit one.txt 0; age ab-newcommit 30
G -C "$T/wt-ab-newcommit" log -1 --format=%ct > "$T/newcommit.ct"
mkwt ab-live;       dirty ab-live 200; mkdir -p "$T/wt-ab-live/web"; age ab-live 30
mkwt ab-livesess;   dirty ab-livesess 200; age ab-livesess 30
mkwt ab-launchd;    dirty ab-launchd 200; age ab-launchd 30
mkwt ab-denyme;     dirty ab-denyme 200; age ab-denyme 30
mkwt ab-big;        dirty ab-big 40000; age ab-big 30
mkwt ab-cred;       dirty ab-cred 200; echo "TOKEN=x" > "$T/wt-ab-cred/.env"; age ab-cred 30
mkwt ab-edge-6;     dirty ab-edge-6 200; age ab-edge-6 6
mkwt ab-edge-8;     dirty ab-edge-8 200; age ab-edge-8 8
mkwt ab-locked;     dirty ab-locked 200; age ab-locked 30; G -C "$PRIMARY" worktree lock "$T/wt-ab-locked"
mkwt ab-detached;   dirty ab-detached 200; age ab-detached 30; G -C "$T/wt-ab-detached" checkout -q --detach
age ab-detached 30
# What the candidates hold, to compare with what the archive restores.
snapshot() {
  local n
  for n in old detached; do
    mkdir -p "$T/expect-$n"
    cp "$T/wt-ab-$n/notes.txt" "$T/wt-ab-$n/stray.db" "$T/expect-$n/"
    cp "$T/wt-ab-$n/docs/plan.md" "$T/expect-$n/plan.md"
    cp "$T/wt-ab-$n/README.md" "$T/expect-$n/README.md"
  done
  OLD_HEAD="$(git -C "$T/wt-ab-old" rev-parse HEAD)"
}
snapshot
# Drop a candidate's worktree (its branch with it) and make it again as the fixture made it.
recreate() { # <name>...
  local n
  for n in "$@"; do
    rm -rf "${T:?}/wt-ab-$n"; G -C "$PRIMARY" worktree prune; G -C "$PRIMARY" branch -q -D "ab-$n" 2>/dev/null
    mkwt "ab-$n"
    case "$n" in
      clean) commit ab-clean one.txt 30; age ab-clean 30 ;;
      old) dirty ab-old 200; age ab-old 30 ;;
      detached) dirty ab-detached 200; G -C "$T/wt-ab-detached" checkout -q --detach; age ab-detached 30 ;;
      edge-8) dirty ab-edge-8 200; age ab-edge-8 8 ;;
    esac
  done
}

# ─── Stubs and env ────────────────────────────────────────────────────────────

STUBS="$T/stubs"; mkdir -p "$STUBS"
LSOF_CWD_FILE="$T/lsof-cwd.txt"; LSOF_OPEN_FILE="$T/lsof-open.txt"; export LSOF_CWD_FILE LSOF_OPEN_FILE
printf 'p4242\nn%s\n' "$T/wt-ab-live/web" > "$LSOF_CWD_FILE"; printf 'p1\nn/dev/null\n' > "$LSOF_OPEN_FILE"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
cat > "$STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
[ -z "${LSOF_FAIL:-}" ] || exit 1
if [ -n "${LSOF_TOUCH_AT:-}" ]; then
  n=$(( $(cat "$LSOF_COUNT" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$LSOF_COUNT"
  if [ "$n" -ge "$LSOF_TOUCH_AT" ]; then
    [ -d "$WT_ROOT/wt-ab-$LSOF_TOUCH_TREE" ] && { echo touched > "$WT_ROOT/wt-ab-$LSOF_TOUCH_TREE/touched.txt"; echo y > "$WT_ROOT/touch-fired"; }
  fi
fi
case " $* " in
  *" -d cwd "*) cat "$LSOF_CWD_FILE" ;;
  *) cat "$LSOF_OPEN_FILE" ;;
esac
STUB
REAL_TAR="$(command -v tar)"; export REAL_TAR
cat > "$STUBS/tar" <<'STUB'
#!/usr/bin/env bash
if [ -n "${TAR_DROP:-}" ] && [ "$1" = -cf ]; then exec "$REAL_TAR" -cf "$2" -T /dev/null; fi
exec "$REAL_TAR" "$@"
STUB
REAL_DATE="$(command -v date)"; export REAL_DATE
cat > "$STUBS/date" <<'STUB'
#!/usr/bin/env bash
if [ -n "${FAKE_DATE:-}" ] && [ "$*" = "-u +%F" ]; then echo "$FAKE_DATE"; exit 0; fi
exec "$REAL_DATE" "$@"
STUB
chmod +x "$STUBS"/*
WT_ROOT="$T"; LSOF_COUNT="$T/lsof-count"; export WT_ROOT LSOF_COUNT
SESSIONS="$T/claude-sessions"; PROJECTS="$T/claude-projects"; mkdir -p "$SESSIONS" "$PROJECTS/p"
# A live Claude session standing in wt-ab-livesess: its pid is alive and its command line carries its id.
LIVE_SID="0000aaaa-0000-4000-8000-0000000000e7"
python3 -c 'import time; time.sleep(900)' "$LIVE_SID" </dev/null >/dev/null 2>&1 &
live_pid=$!; disown "$live_pid" 2>/dev/null || true
printf '{"pid":%s,"sessionId":"%s","cwd":"%s","name":"worker7"}\n' "$live_pid" "$LIVE_SID" "$T/wt-ab-livesess" \
  > "$SESSIONS/$live_pid.json"
printf '{"type":"system","sessionId":"%s","cwd":"%s"}\n' "$LIVE_SID" "$T/wt-ab-livesess" > "$PROJECTS/p/$LIVE_SID.jsonl"
# A launchd job that runs a script from wt-ab-launchd: no process holds it between runs.
mkdir -p "$T/launchagents"
python3 -c 'import plistlib, sys; plistlib.dump({"Label": "com.test.ab-launchd", "ProgramArguments": ["/bin/sh", sys.argv[1] + "/run.sh"]}, open(sys.argv[2], "wb"))' \
  "$T/wt-ab-launchd" "$T/launchagents/com.test.ab-launchd.plist"
SPOT="$T/spotcheck.log"
export CC_WJ_CONFIG="$T/no-config" CC_WJ_ROOT="$T" CC_WJ_LOG="$T/wj.log" CC_WJ_STATE_DIR="$T/state"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_CLAUDE_SESSIONS="$SESSIONS" CC_WJ_CLAUDE_PROJECTS="$PROJECTS"
export CC_WJ_CODEX_LOCKS="$T/no-codex-locks" CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite"
export CC_WJ_ARCHIVE_DIR="$T/archive" CC_WJ_RECLAIM_PUSHED=0
export CC_WJ_LAUNCHAGENTS_DIRS="$T/launchagents" CC_WJ_SPOTCHECK_LOG="$SPOT"
export CC_WJ_ABANDON_ARCHIVE_MAX_BYTES=20000 CC_WJ_DENY_NAMES=denyme
unset CC_WJ_NEW_RULES_MODE CC_WJ_PROMOTED_RULES CC_WJ_ABANDON_DAYS
# Every call starts a new day for the abandon pass (its stamp is cleared) unless KEEP_STAMP is set.
wj() { [ -n "${KEEP_STAMP:-}" ] || rm -f "$CC_WJ_STATE_DIR/abandon-pass"; local sa=(--repo "$PRIMARY"); [ -z "${UNSCOPED:-}" ] || sa=(); PATH="$STUBS:$PATH" bash "${WJS:-$WJ}" ${sa[@]+"${sa[@]}"} "$@" 2>&1; }

block() { awk -v tail="/wt-$2" '/^  WORKTREE / { on = (substr($0, length($0) - length(tail) + 1) == tail) } on' "$1"; }
says() { block "$1" "$2" | grep -qF -- "$3"; }
judged() { block "$1" "$2" | grep -qxF "    classification: $3"; }
would() { grep -F "WOULD-ARCHIVE-RECLAIM $T/wt-$1 " "$SPOT"; }
CANDIDATES="old clean detached edge-8"
ONLY_CLEAN="denyme ab-old ab-detached ab-edge-8"
KEPT="recent newcommit live livesess launchd denyme big cred edge-6 locked"

# ─── shadow (the default): decides nothing, logs what it would do ────────────

: > "$SPOT"
wj > "$T/report-shadow.txt"
for n in $CANDIDATES; do
  check "shadow: ab-$n is logged WOULD-ARCHIVE-RECLAIM with its reason, idle days and bytes" \
    bash -c 'grep -F "WOULD-ARCHIVE-RECLAIM $1/wt-ab-$2 " "$3" | grep -Eq "reason=KEEP\([a-z]+(=[0-9]+)?\) idle_days=[0-9]+ archive_bytes=[0-9]+$"' _ "$T" "$n" "$SPOT"
  check "shadow: ab-$n is still kept as before" \
    bash -c 'grep -A2 -F "/wt-ab-$2" "$1" | grep -qE "classification: KEEP\((unlanded|unrebuildable=[0-9]+)\)"' _ "$T/report-shadow.txt" "$n"
  check "shadow: the report carries the same line for ab-$n" says "$T/report-shadow.txt" "ab-$n" "WOULD-ARCHIVE-RECLAIM $T/wt-ab-$n "
done
check "shadow: idle_days counts the tree's age (30 days)" bash -c 'would() { grep -F "WOULD-ARCHIVE-RECLAIM $1/wt-ab-old " "$2"; }; would "$1" "$2" | grep -Eq "idle_days=(29|30)"' _ "$T" "$SPOT"
check "shadow: ab-old's archive_bytes covers what it holds (at least the 200-byte ignored file)" \
  bash -c 'b="$(grep -F "WOULD-ARCHIVE-RECLAIM $1/wt-ab-old " "$2" | sed "s/.*archive_bytes=//")"; [ "$b" -ge 200 ]' _ "$T" "$SPOT"
check "shadow: the clean unlanded tree reads reason=KEEP(unlanded)" \
  bash -c 'grep -F "WOULD-ARCHIVE-RECLAIM $1/wt-ab-clean " "$2" | grep -qF "reason=KEEP(unlanded)"' _ "$T" "$SPOT"
for n in $KEPT; do
  refute "shadow: ab-$n is not logged" bash -c 'grep -qF "WOULD-ARCHIVE-RECLAIM $1/wt-ab-$2 " "$3"' _ "$T" "$n" "$SPOT"
done
check "shadow: the report counts the trees the rule would free and decides nothing" \
  grep -qE "rule-effect: abandon-archive \(shadow: logged only, decides nothing\) trees=4 " "$T/report-shadow.txt"
wj --apply > "$T/apply-shadow.txt"
check "shadow --apply removes nothing" bash -c 'for n in '"$CANDIDATES $KEPT"'; do [ -d "$1/wt-ab-$n" ] || exit 1; done' _ "$T"
check "  and archives nothing" test ! -e "$T/archive"

# ─── the reasons that keep a tree, in a report ───────────────────────────────

check "kept: a file written today keeps ab-recent" says "$T/report-shadow.txt" ab-recent "abandon-archive: kept:"
check "kept: a commit made today keeps ab-newcommit although every file is old" says "$T/report-shadow.txt" ab-newcommit "newer than 7 days"
check "kept: a six-day-old tree is below the line (ab-edge-6)" says "$T/report-shadow.txt" ab-edge-6 "abandon-archive: kept:"
check "kept: a live registered session in the tree keeps it (ab-livesess)" says "$T/report-shadow.txt" ab-livesess "active Claude session"
check "kept: a launchd job that runs from the tree keeps it (ab-launchd)" says "$T/report-shadow.txt" ab-launchd "launchd"
check "kept: a locked tree keeps (ab-locked)" says "$T/report-shadow.txt" ab-locked "locked"
check "an eight-day-old tree is past the line (ab-edge-8)" bash -c 'grep -qF "WOULD-ARCHIVE-RECLAIM $1/wt-ab-edge-8 " "$2"' _ "$T" "$SPOT"
# ─── once a day: the abandon pass is asked once per UTC date ─────────────────
# Abandoned trees are days idle, so an hourly re-judge repeats work. The stamp holds the date, and the
# apply and rule mode, of the last pass that ran to its end.

STAMP="$T/state/abandon-pass"
asked() { says "$1" ab-old "WOULD-ARCHIVE-RECLAIM $T/wt-ab-old "; }  # the report carries the line; the spot-check log tells a change once
UNSCOPED=1 FAKE_DATE=2030-01-01 wj > "$T/report-day1.txt"
check "once a day: the first sweep of a day asks (ab-old is reported)" asked "$T/report-day1.txt"
check "  and writes the day's stamp, with the mode it ran in" grep -qxF "2030-01-01 apply=0 auto=0" "$STAMP"
KEEP_STAMP=1 UNSCOPED=1 FAKE_DATE=2030-01-01 wj > "$T/report-day1b.txt"
refute "once a day: a second sweep the same day does not ask" asked "$T/report-day1b.txt"
check "  and says so in the report" grep -qF "abandon-archive: already asked today" "$T/report-day1b.txt"
check "  while the ordinary classification still runs (ab-old is still KEEP)" \
  bash -c 'grep -A2 -F "/wt-ab-old" "$1" | grep -qE "classification: KEEP\("' _ "$T/report-day1b.txt"
KEEP_STAMP=1 UNSCOPED=1 FAKE_DATE=2030-01-02 wj > "$T/report-day2.txt"
check "once a day: the next UTC day asks again" asked "$T/report-day2.txt"
check "  and moves the stamp to that day" grep -qxF "2030-01-02 apply=0 auto=0" "$STAMP"
KEEP_STAMP=1 UNSCOPED=1 FAKE_DATE=2030-01-02 CC_WJ_PROMOTED_RULES=abandon-archive wj > "$T/report-day2-auto.txt"
check "once a day: the same day in another rule mode asks (a promotion is not held back a day)" \
  judged "$T/report-day2-auto.txt" ab-old "REMOVABLE(abandoned)"
rm -f "$STAMP"
UNSCOPED=1 FAKE_DATE=2030-01-03 LSOF_FAIL=1 wj > "$T/report-blind.txt"
refute "interrupted: a pass that could not read the processes writes no stamp" test -e "$STAMP"
KEEP_STAMP=1 UNSCOPED=1 FAKE_DATE=2030-01-03 wj > "$T/report-day3.txt"
check "  so the next sweep of that day asks" asked "$T/report-day3.txt"
rm -f "$STAMP"
G -C "$PRIMARY" remote set-url origin "$T/nowhere.git"
UNSCOPED=1 FAKE_DATE=2030-01-04 wj > "$T/report-skipped.txt"
G -C "$PRIMARY" remote set-url origin "$T/origin.git"
check "interrupted: the repository's base could not be fetched (the sweep skipped it)" grep -qF "so no worktree in it can be shown landed" "$T/report-skipped.txt"
refute "  and a skipped repository writes no stamp" test -e "$STAMP"
rm -f "$STAMP"

# Only a sweep of the whole machine stamps the day: a SessionEnd or manual sweep names one repository
# (--repo), and its stamp would hold back every other repository's pass until tomorrow.
G clone -q "$T/origin.git" "$T/other" 2>/dev/null
G -C "$T/other" worktree add -q -b b-old "$T/wt-b-old" main
commit b-old one.txt 30; age b-old 30
FAKE_DATE=2030-03-01 wj > "$T/report-scoped.txt"
refute "scoped: a sweep of one repository (--repo) writes no stamp" test -e "$STAMP"
printf '%s\n' "2030-03-01 apply=0 auto=0" > "$STAMP"
KEEP_STAMP=1 FAKE_DATE=2030-03-01 wj --repo "$T/other" > "$T/report-scoped2.txt"
check "scoped: a sweep that names repositories asks although the whole-machine pass ran today" \
  says "$T/report-scoped2.txt" b-old "WOULD-ARCHIVE-RECLAIM $T/wt-b-old "
rm -f "$STAMP"
# A live session whose transcript cannot be read keeps the tree and leaves the pass unfinished (the scope
# in which the claim scan itself fails; in per-tree scope the record keeps nothing and the pass completes).
chmod 000 "$PROJECTS/p/$LIVE_SID.jsonl"
UNSCOPED=1 CC_WJ_UNKNOWN_SESSION_SCOPE=global FAKE_DATE=2030-03-03 wj > "$T/report-unread.txt"
chmod 644 "$PROJECTS/p/$LIVE_SID.jsonl"
refute "unread: a pass that could not read a live session's transcript writes no stamp" test -e "$STAMP"
rm -f "$STAMP"
# A repository whose lock another live sweep holds was not judged; the day is not stamped. A fresh lock
# directory with no pid is read as a sweep between its mkdir and its writes.
mkdir "$PRIMARY/.git/cc-reaper-worktree-janitor.lock"
UNSCOPED=1 FAKE_DATE=2030-03-02 wj --apply > "$T/report-lock.txt"
rmdir "$PRIMARY/.git/cc-reaper-worktree-janitor.lock"
check "lock yield: the repository was left to another live sweep" grep -qF "deferred to it and removed nothing" "$T/report-lock.txt"
refute "  and a repository that yielded writes no stamp" test -e "$STAMP"
rm -f "$STAMP"

# ─── off ─────────────────────────────────────────────────────────────────────

: > "$SPOT"
CC_WJ_ABANDON_DAYS=0 wj > "$T/report-off.txt"
refute "CC_WJ_ABANDON_DAYS=0: the rule logs nothing" grep -qF "WOULD-ARCHIVE-RECLAIM" "$SPOT"
refute "  and says nothing in the report" grep -qF "abandon-archive" "$T/report-off.txt"
: > "$SPOT"
CC_WJ_ABANDON_DAYS=40 wj > "$T/report-40.txt"
refute "CC_WJ_ABANDON_DAYS=40: a 30-day-old tree is not abandoned yet" grep -qF "WOULD-ARCHIVE-RECLAIM" "$SPOT"

# ─── apply, archive failure: tree kept, error logged ─────────────────────────

: > "$T/blocked-archive"
CC_WJ_ARCHIVE_DIR="$T/blocked-archive" CC_WJ_PROMOTED_RULES=abandon-archive wj --apply > "$T/apply-fail.txt"
check "archive failure: every candidate is still there" bash -c 'for n in '"$CANDIDATES"'; do [ -d "$1/wt-ab-$n" ] || exit 1; done' _ "$T"
check "  and the report says archiving failed" says "$T/apply-fail.txt" ab-old "kept: archiving"
check "  and the janitor log names the failure" grep -qF "ARCHIVE-FAILED $T/wt-ab-old" "$T/wj.log"
check "  and the tracked edit is still in the tree" grep -q "edited by hand" "$T/wt-ab-old/README.md"

# An archive that leaves a file out is caught by the read-back, and the tree stays.
rm -rf "${T:?}/archive"
TAR_DROP=1 CC_WJ_PROMOTED_RULES=abandon-archive wj --apply > "$T/apply-drop.txt"
check "archive read-back: an archive that omits files keeps every candidate that has files to archive" bash -c 'for n in old detached edge-8; do [ -d "$1/wt-ab-$n" ] || exit 1; done' _ "$T"
check "  and the report says the untracked or ignored files could not be verified" says "$T/apply-drop.txt" ab-old "could not be archived and verified"
check "  and a failed attempt leaves no archive directory behind (only ab-clean's, which succeeded)" \
  bash -c 'n="$(ls "$1/archive/primary" | wc -l | tr -d " ")"; [ "$n" = 1 ] && ls "$1/archive/primary" | grep -q "^wt-ab-clean-"' _ "$T"
# ab-clean has nothing but commits, which the bundle carries: it went. Put it back for what follows.
recreate clean
# A tree written into between the scan and the removal is asked again and kept. ab-clean is the only candidate
# (the others are deny-listed for this run), so the order of removal cannot matter; the scans make the first
# two lsof calls and the third, the one before its removal, writes a file into it.
rm -rf "${T:?}/archive"; rm -f "$LSOF_COUNT" "$T/touch-fired"
LSOF_TOUCH_AT=3 LSOF_TOUCH_TREE=clean CC_WJ_DENY_NAMES="$ONLY_CLEAN" CC_WJ_PROMOTED_RULES=abandon-archive wj --apply > "$T/apply-touched.txt"
check "recheck: the file was written after the scan, during a removal" test -e "$T/touch-fired"
check "recheck: a tree written into between the scan and the removal is kept" test -d "$T/wt-ab-clean"
check "  and the report says abandon-archive no longer holds" says "$T/apply-touched.txt" ab-clean "abandon-archive no longer holds"
rm -f "$LSOF_COUNT"
# The others went through; make the four again.
recreate clean old detached edge-8
snapshot
rm -rf "${T:?}/archive"

# ─── apply: archive, verify, remove ──────────────────────────────────────────

: > "$SPOT"
CC_WJ_PROMOTED_RULES=abandon-archive wj > "$T/report-promoted.txt"
for n in $CANDIDATES; do
  check "promoted dry run: ab-$n is REMOVABLE(abandoned)" judged "$T/report-promoted.txt" "ab-$n" "REMOVABLE(abandoned)"
done
check "promoted dry run: the tree is still there" test -d "$T/wt-ab-old"
refute "promoted dry run: nothing is archived" test -e "$T/archive"
CC_WJ_PROMOTED_RULES=abandon-archive wj --apply > "$T/apply-promoted.txt"
for n in $CANDIDATES; do
  check "apply: ab-$n is removed" test ! -e "$T/wt-ab-$n"
  check "  and its branch remains" git -C "$PRIMARY" show-ref -q --verify "refs/heads/ab-$n"
done
check "apply: the kept trees remain" bash -c 'for n in '"$KEPT"'; do [ -d "$1/wt-ab-$n" ] || exit 1; done' _ "$T"
ARCH="$(ls -d "$T"/archive/primary/wt-ab-old-* 2>/dev/null | head -n 1)"
check "apply: the archive directory is <archive>/<repo>/<tree>-<UTC>.<random>" \
  bash -c 'printf "%s\n" "$1" | grep -Eq "/archive/primary/wt-ab-old-[0-9]{8}T[0-9]{6}Z\.[A-Za-z0-9]+$"' _ "$ARCH"
check "apply: the archive holds a bundle, a diff, an untracked tar and an ignored tar" \
  bash -c 'cd "$1" && [ -s commits.bundle ] && [ -s tracked.diff ] && [ -s untracked.tar ] && [ -s ignored.tar ] && [ -s MANIFEST.txt ]' _ "$ARCH"
check "apply: index.tsv gains a row naming the tree, its branch, its HEAD and the archive" \
  bash -c 'grep -F "$1" "$2/archive/index.tsv" | grep -F "ab-old" | grep -qF "$3"' _ "$T/wt-ab-old" "$T" "$OLD_HEAD"
check "apply: the log says what was archived" grep -qF "archived (abandon-archive) $T/wt-ab-old" "$T/wj.log"
# The archive alone restores the work: a clone gets the commits from the bundle, the diff applies, the tars unpack.
restore() { # <name> <archive dir>
  local n="$1" a="$2" r="$T/restore-$1"
  git clone -q "$T/origin.git" "$r" 2>/dev/null || return 1
  git -C "$r" fetch -q "$a/commits.bundle" "refs/heads/ab-$n:refs/heads/ab-$n" 2>/dev/null || return 1
  git -C "$r" checkout -q "ab-$n" 2>/dev/null || return 1
  git -C "$r" apply "$a/tracked.diff" || return 1
  tar -xf "$a/untracked.tar" -C "$r" || return 1
  tar -xf "$a/ignored.tar" -C "$r" || return 1
}
check "restore: bundle, diff and tars rebuild ab-old" restore old "$ARCH"
check "restore: the two commits are back" test "$(git -C "$T/restore-old" rev-parse HEAD)" = "$OLD_HEAD"
check "restore: the tracked edit is back" cmp -s "$T/restore-old/README.md" "$T/expect-old/README.md"
check "restore: the untracked files are back" bash -c 'cmp -s "$1/notes.txt" "$2/notes.txt" && cmp -s "$1/docs/plan.md" "$2/plan.md"' _ "$T/restore-old" "$T/expect-old"
check "restore: the ignored file is back" cmp -s "$T/restore-old/stray.db" "$T/expect-old/stray.db"
DARCH="$(ls -d "$T"/archive/primary/wt-ab-detached-* 2>/dev/null | head -n 1)"
check "a detached HEAD's commits are in its bundle too" \
  bash -c 'git -C "$1" bundle list-heads "$2/commits.bundle" | grep -qF "$3"' _ "$PRIMARY" "$DARCH" "$(git -C "$PRIMARY" rev-parse refs/heads/ab-detached)"
CARCH="$(ls -d "$T"/archive/primary/wt-ab-clean-* 2>/dev/null | head -n 1)"
check "a clean tree archives its commits and nothing else" \
  bash -c 'cd "$1" && [ -s commits.bundle ] && [ ! -e tracked.diff ] && [ ! -e untracked.tar ] && [ ! -e ignored.tar ]' _ "$CARCH"
check "apply: nothing was deleted from the archive by a second run" \
  bash -c 'n="$(ls "$1/archive/primary" | wc -l)"; PATH="$2:$PATH" CC_WJ_PROMOTED_RULES=abandon-archive bash "$3" --repo "$4" --apply >/dev/null 2>&1; [ "$(ls "$1/archive/primary" | wc -l)" -ge "$n" ]' _ "$T" "$STUBS" "$WJ" "$PRIMARY"

# ─── promotion is one line of the installed config ───────────────────────────

check "the shipped config names the rule on probation and its knob" \
  bash -c 'grep -q "CC_WJ_ABANDON_DAYS:=7" "$1" && grep -q "abandon-archive" "$1"' _ "$ROOT_DIR/config/worktree-janitor.conf"
cp "$ROOT_DIR/config/worktree-janitor.conf" "$T/promote.conf"
check "the documented one-line promotion (sed) adds abandon-archive to CC_WJ_PROMOTED_RULES" \
  bash -c 'sed -i.bak "s/^\(: \"\${CC_WJ_PROMOTED_RULES:=.*\)}\"\$/\1 abandon-archive}\"/" "$1" && (unset CC_WJ_PROMOTED_RULES; . "$1"; case " $CC_WJ_PROMOTED_RULES " in *" abandon-archive "*) exit 0 ;; esac; exit 1)' _ "$T/promote.conf"
check "  and the shipped config alone leaves it on probation" \
  bash -c '(unset CC_WJ_PROMOTED_RULES; . "$1"; case " $CC_WJ_PROMOTED_RULES " in *" abandon-archive "*) exit 1 ;; esac; exit 0)' _ "$ROOT_DIR/config/worktree-janitor.conf"

# ─── mutants: remove one guard, the matching tree must turn removable ────────
# The trees the guards keep are still there: the run above removed only the candidates.

mutant() { # <name> <tree> <old> <new> [<old> <new>]...
  local name="$1" tree="$2" f="$T/mutant-$1.sh"
  shift 2
  if ! python3 - "$WJ" "$f" "$@" <<'PY'
import sys
src, dst = sys.argv[1], sys.argv[2]
s = open(src).read()
pairs = sys.argv[3:]
for old, new in zip(pairs[::2], pairs[1::2]):
    if s.count(old) != 1:
        sys.exit("mutation target not found exactly once: %r (%d)" % (old, s.count(old)))
    s = s.replace(old, new)
open(dst, "w").write(s)
PY
  then nok "mutant $name could not be built"; return 1; fi
  WJS="$f" CC_WJ_PROMOTED_RULES=abandon-archive wj > "$T/mutant-$name.txt"
  if judged "$T/mutant-$name.txt" "$tree" "REMOVABLE(abandoned)"; then ok "mutant $name is killed: $tree turns REMOVABLE without the guard"
  else nok "mutant $name survives: $tree is still kept without the guard"; fi
}
mutant holder ab-live \
  '  if _cc_wj_held "$work" "$wt"; then _CC_WJ_AB_WHY="a process holds it"; return 1; fi' ':'
mutant commit-time ab-newcommit \
  '  [ $((now - ct)) -ge $((hours * 3600)) ] || { _CC_WJ_AB_WHY="its last commit is newer than $days days"; return 1; }' ':'
# The idle question is also asked before a tree's status is read (stima-api#13464), at a window no
# longer than this rule's, and keeps these two trees there first; the mutant removes both.
PREGATE_IDLE=('              pg_idle="$(_cc_wj_idle "$wt_path" "$pg_short")"' '              pg_idle=yes'
  '                if [ "$(_cc_wj_idle "$wt_path" "$pg_long")" != yes ]; then' '                if false; then')
mutant file-idle ab-recent \
  '  [ "$(_cc_wj_idle "$wt" "$hours")" = yes ] || { _CC_WJ_AB_WHY="a file or git'"'"'s HEAD or index changed within $days days, or the tree could not be read"; return 1; }' ':' \
  "${PREGATE_IDLE[@]}"
mutant file-idle-edge ab-edge-6 \
  '  [ "$(_cc_wj_idle "$wt" "$hours")" = yes ] || { _CC_WJ_AB_WHY="a file or git'"'"'s HEAD or index changed within $days days, or the tree could not be read"; return 1; }' ':' \
  "${PREGATE_IDLE[@]}"
mutant live-session ab-livesess \
  '    0) _CC_WJ_AB_WHY="$_CC_WJ_ACTIVE_REASON"; return 1 ;;' '    0) ;;'
mutant launchd ab-launchd \
  '  [ -z "$f" ] || { _CC_WJ_AB_WHY="$f"; return 1; }' ':'
mutant credential ab-cred \
  '    elif _cc_wj_sensitive_name "${p##*/}"; then' '    elif false; then'
mutant byte-cap ab-big \
  '  if [ "$total" -gt "$maxb" ]; then' '  if false; then'

# The once-a-day stamp: each rule of it, removed from a copy, must show in a sweep.
stamp_mutant() { # <name> <what must happen> <old> <new> [...]
  local name="$1" what="$2" f="$T/mutant-$1.sh"
  shift 2
  if ! python3 - "$WJ" "$f" "$@" <<'PY'
import sys
src, dst = sys.argv[1], sys.argv[2]
s = open(src).read()
pairs = sys.argv[3:]
for old, new in zip(pairs[::2], pairs[1::2]):
    if s.count(old) != 1:
        sys.exit("mutation target not found exactly once: %r (%d)" % (old, s.count(old)))
    s = s.replace(old, new)
open(dst, "w").write(s)
PY
  then nok "mutant $name could not be built"; return 1; fi
  recreate clean old detached edge-8
  rm -f "$STAMP"
  case "$what" in
    same-day) WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-01 wj > "$T/mutant-$name-1.txt"
              KEEP_STAMP=1 WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-01 wj > "$T/mutant-$name.txt"
              if asked "$T/mutant-$name.txt"; then ok "mutant $name is killed: a second sweep the same day asks again"
              else nok "mutant $name survives: the second sweep of the day still skipped the pass"; fi ;;
    next-day) WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-01 wj > "$T/mutant-$name-1.txt"
              KEEP_STAMP=1 WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-02 wj > "$T/mutant-$name.txt"
              if ! asked "$T/mutant-$name.txt"; then ok "mutant $name is killed: the next day is still skipped"
              else nok "mutant $name survives: the next day asked"; fi ;;
    blind)    WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-03 LSOF_FAIL=1 wj > "$T/mutant-$name.txt"
              if [ -e "$STAMP" ]; then ok "mutant $name is killed: a pass that could not read the processes wrote its stamp"
              else nok "mutant $name survives: no stamp after a blind pass"; fi ;;
    skipped)  G -C "$PRIMARY" remote set-url origin "$T/nowhere.git"
              WJS="$f" UNSCOPED=1 FAKE_DATE=2030-02-04 wj > "$T/mutant-$name.txt"
              G -C "$PRIMARY" remote set-url origin "$T/origin.git"
              if [ -e "$STAMP" ]; then ok "mutant $name is killed: a skipped repository wrote the stamp"
              else nok "mutant $name survives: no stamp after a skipped repository"; fi ;;
    scoped-write) WJS="$f" FAKE_DATE=2030-02-05 wj > "$T/mutant-$name.txt"
              if [ -e "$STAMP" ]; then ok "mutant $name is killed: a sweep of one repository wrote the stamp"
              else nok "mutant $name survives: no stamp after a scoped sweep"; fi ;;
    scoped-read)  printf '%s\n' "2030-02-06 apply=0 auto=0" > "$STAMP"
              KEEP_STAMP=1 WJS="$f" FAKE_DATE=2030-02-06 wj > "$T/mutant-$name.txt"
              if ! asked "$T/mutant-$name.txt"; then ok "mutant $name is killed: a sweep of named repositories honoured the stamp"
              else nok "mutant $name survives: a scoped sweep asked despite the stamp"; fi ;;
    lock)     mkdir "$PRIMARY/.git/cc-reaper-worktree-janitor.lock"
              UNSCOPED=1 WJS="$f" FAKE_DATE=2030-02-07 wj --apply > "$T/mutant-$name.txt"
              rmdir "$PRIMARY/.git/cc-reaper-worktree-janitor.lock"
              if [ -e "$STAMP" ]; then ok "mutant $name is killed: a repository that yielded to another sweep was stamped"
              else nok "mutant $name survives: no stamp after a lock yield"; fi ;;
  esac
  rm -f "$STAMP"
}
stamp_mutant stamp-ignored same-day \
  '    if [ "$ab_scoped" -eq 0 ] && [ "$(cat "$ab_stamp" 2>/dev/null)" = "$ab_key" ]; then' '    if false; then'
stamp_mutant date-ignored next-day \
  'ab_key="$(date -u +%F) apply=' 'ab_key="day apply='
stamp_mutant blind-ignored blind \
  ' && [ "$ab_blind" -eq 0 ]; then' '; then'
stamp_mutant skipped-ignored skipped \
  ' && [ "$skipped" -eq 0 ] && [ "$ab_blind" -eq 0 ]; then' ' && [ "$ab_blind" -eq 0 ]; then'

stamp_mutant scoped-write-allowed scoped-write \
  ' && [ "$ab_scoped" -eq 0 ] && [ "$budget_hit" -eq 0 ]' ' && [ "$budget_hit" -eq 0 ]'
stamp_mutant scoped-read-allowed scoped-read \
  '    if [ "$ab_scoped" -eq 0 ] && [ "$(cat "$ab_stamp" 2>/dev/null)" = "$ab_key" ]; then' '    if [ "$(cat "$ab_stamp" 2>/dev/null)" = "$ab_key" ]; then'
stamp_mutant lock-yield-ignored lock \
  '        [ "$lock_rc" -ne 2 ] || ab_blind=1
' ''

# Guards that act at the removal: run --apply, and the victim tree must be gone.
mutant_apply() { # <name> <victim> <what the mutant does> <run environment: NAME=value ...> <old> <new>
  local name="$1" victim="$2" what="$3" runenv="$4" f="$T/mutant-$1.sh" kv
  shift 4
  if ! python3 - "$WJ" "$f" "$@" <<'PY'
import sys
src, dst = sys.argv[1], sys.argv[2]
s = open(src).read()
pairs = sys.argv[3:]
for old, new in zip(pairs[::2], pairs[1::2]):
    if s.count(old) != 1:
        sys.exit("mutation target not found exactly once: %r (%d)" % (old, s.count(old)))
    s = s.replace(old, new)
open(dst, "w").write(s)
PY
  then nok "mutant $name could not be built"; return 1; fi
  recreate clean old detached edge-8
  rm -rf "${T:?}/archive"; rm -f "$LSOF_COUNT" "$T/blocked-archive" "$T/touch-fired"; : > "$T/blocked-archive"
  ( for kv in $runenv; do export "$kv"; done
    case "$runenv" in *LSOF_TOUCH_AT*) export CC_WJ_DENY_NAMES="$ONLY_CLEAN" ;; esac
    WJS="$f" CC_WJ_PROMOTED_RULES=abandon-archive wj --apply > "$T/mutant-$name.txt" )
  case "$runenv" in *LSOF_TOUCH_AT*) [ -e "$T/touch-fired" ] || { nok "mutant $name: the write the mutant must miss never happened (lsof calls: $(cat "$LSOF_COUNT" 2>/dev/null))"; return 1; } ;; esac
  if [ ! -e "$T/wt-ab-$victim" ]; then ok "mutant $name is killed: ab-$victim is removed $what"
  else nok "mutant $name survives: ab-$victim stays $what"; fi
}
mutant_apply archive-failure-ignored old "though its archive could not be made" "CC_WJ_ARCHIVE_DIR=$T/blocked-archive" \
  '    if ! _cc_wj_abandon_archive "$repo" "$wt_path" "$branch" "$ab_plan"; then' '    if false; then'
mutant_apply recheck-skipped clean "after it was written into since the scan" "LSOF_TOUCH_AT=3 LSOF_TOUCH_TREE=clean" \
  '              if ! _cc_wj_abandon_judge "$work" "$wt_path" "$branch" "$ab_plan" "$ab_days"; then' '              if false; then'
mutant_apply readback-skipped old "though its archive omits files" "TAR_DROP=1" \
  '          cmp -s "$f" "$tmp/$rel" || { rc=1; break; }' '          :'

echo "# $failures failure(s)"
[ "$failures" -eq 0 ]
