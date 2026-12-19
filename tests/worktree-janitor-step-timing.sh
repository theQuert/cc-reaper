#!/usr/bin/env bash
# worktree-janitor: per-phase step timing (stima-api#13464). Measurement only.
#   An apply phase logs one `<phase> phase steps:` line, on the normal end and on the budget-exhausted
#   end, whose step seconds add up to the phase's elapsed and whose trees= is the examined count. A
#   tree at or over CC_WJ_SLOW_TREE_SECS gets one `slow tree:` line naming its basename only. The
#   existing phase lines keep their exact format. The steps line ends with status_trees= and
#   holders_trees=, the trees the status read and any holder step ran for.
#   (e) A tree the cheaper questions keep (the deny list, the session's own checkout, not idle at the
#   shortest window any removal asks) is kept before the status and holder reads; the removed and kept
#   sets are the base's, and the recheck still runs for every removal candidate.
#   (f) With CC_WJ_ABANDON_DAYS below the idle window, that shorter window is the one asked.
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
same() { if [ "$2" = "$3" ]; then ok "$1"; else nok "$1 (got '$2', want '$3')"; fi; }

T="$(cd "$(mktemp -d)" && pwd -P)"
[ -n "${WJ_KEEP_TMP:-}" ] || trap 'rm -rf "$T"' EXIT
[ -z "${WJ_KEEP_TMP:-}" ] || echo "# kept: $T"
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
G() { git -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

ORIGIN="$T/origin.git"; PRIMARY="$T/primary"; WTS="$HOME/wts"; mkdir -p "$WTS"
G init -q --bare "$ORIGIN" -b main
G clone -q "$ORIGIN" "$PRIMARY" 2>/dev/null
printf 'node_modules/\n' > "$PRIMARY/.gitignore"
echo init > "$PRIMARY/README.md"
G -C "$PRIMARY" add README.md .gitignore
G -C "$PRIMARY" commit -qm init
G -C "$PRIMARY" push -q origin main

mkwt() { # <name> [unlanded]
  G -C "$PRIMARY" worktree add -q -b "$1" "$WTS/wt-$1" main
  if [ "${2:-}" = unlanded ]; then
    echo "$1" > "$WTS/wt-$1/$1.txt"
    G -C "$WTS/wt-$1" add "$1.txt"
    G -C "$WTS/wt-$1" commit -qm "work on $1"
  fi
}
mkwt a unlanded; mkwt b unlanded; mkwt rm1

STUBS="$T/stubs"; SLOW="$T/stubs-slow"; mkdir -p "$STUBS" "$SLOW"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
printf '#!/usr/bin/env bash\nprintf "p1\\nn/\\n"\n' > "$STUBS/lsof"
# A holder scan of 1.2 s: seconds the step lines have to account for, and, against a 1 s budget,
# a phase that examines one worktree and yields.
printf '#!/usr/bin/env bash\nsleep 1.2\nexec "%s/lsof" "$@"\n' "$STUBS" > "$SLOW/lsof"
chmod +x "$STUBS"/* "$SLOW"/*

STATE="$T/state"; mkdir -p "$STATE"
export CC_WJ_CONFIG="$T/no-config" CC_WJ_ROOT="$T/no-root" CC_WJ_STATE_DIR="$STATE"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_CLAUDE_SESSIONS="$T/no-sessions" CC_WJ_CLAUDE_PROJECTS="$T/no-projects"
export CC_WJ_CODEX_LOCKS="$T/no-codex-locks" CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite"
export CC_WJ_ARCHIVE_DIR="$T/no-archive" CC_WJ_RECLAIM_PUSHED=0
export CC_WJ_LAUNCHAGENTS_DIRS="$T/no-launchagents" CC_WJ_SPOTCHECK_LOG="$T/spot.log"
export CC_WJ_GROWTH_TARGETS="$T/no-targets" CC_WJ_GROWTH_SAMPLES="$T/no-samples"
unset CC_WJ_ORDER CC_WJ_NEW_RULES_MODE CC_WJ_SWEEP_BUDGET_SECONDS CC_WJ_SLOW_TREE_SECS CC_DJ_STATE_DIR CC_DJ_GROWTH_TARGETS
# <log> [args...]: one apply run, its own log, the slow holder scan.
wj() { local log=$1; shift; CC_WJ_LOG="$log" PATH="$SLOW:$STUBS:$PATH" bash "$WJ" --repo "$PRIMARY" "$@" 2>&1; }
lines() { sed 's/^\[[^]]*\] //' "$1"; }
field() { sed -n "s/.* $2=\\([0-9]*\\)s\\{0,1\\}\\( .*\\)\\{0,1\\}\$/\\1/p" <<<"$1"; }
stepsum() { # <steps line>: the sum of its step seconds
  local s t=0 v
  for s in status fetch landed holders idle size abandon recheck action other; do
    v="$(field "$1" "$s")"; t=$((t + ${v:-0}))
  done
  echo "$t"
}
EXAMINED_RE='^removal phase examined=[0-9]+ unexamined=[0-9]+ cycle_left=([0-9]+|\?) cycle_runs=([0-9]+|\?)$'
BUDGET_RE='^removal phase budget exhausted: budget=1s elapsed=[0-9]+s unexamined=[0-9]+$'
STEPS_RE='^(removal|trim) phase steps: status=[0-9]+s fetch=[0-9]+s landed=[0-9]+s holders=[0-9]+s idle=[0-9]+s size=[0-9]+s abandon=[0-9]+s recheck=[0-9]+s action=[0-9]+s other=[0-9]+s trees=[0-9]+ elapsed=[0-9]+s status_trees=[0-9]+ holders_trees=[0-9]+$'

# ─── (a) a whole phase ───────────────────────────────────────────────────────

LOG_A="$T/a.log"; rc=0
CC_WJ_ORDER=path wj "$LOG_A" --apply > "$T/a.out" || rc=$?
check "(a) the apply run exits 0 and removes the landed clean tree" bash -c '[ "$1" -eq 0 ] && [ ! -e "$2/wt-rm1" ]' _ "$rc" "$WTS"
same "(a) exactly one removal steps line" "$(lines "$LOG_A" | grep -c '^removal phase steps: ')" 1
steps_a="$(lines "$LOG_A" | grep '^removal phase steps: ' | head -n 1)"
check "(a) in the documented format" grep -Eq "$STEPS_RE" <<<"$steps_a"
examined_a="$(lines "$LOG_A" | sed -n 's/^removal phase examined=\([0-9]*\) .*/\1/p')"
same "(a) trees= is the examined count" "$(sed -n 's/.* trees=\([0-9]*\) .*/\1/p' <<<"$steps_a")" "${examined_a:-none}"
sum_a="$(stepsum "$steps_a")"; el_a="$(field "$steps_a" elapsed)"
check "(a) the step seconds add up to the phase's elapsed, within 2 s (sum=$sum_a elapsed=${el_a:-none})" \
  bash -c '[ -n "$2" ] && [ "$1" -ge 2 ] && d=$(( $1 - $2 )) && [ "${d#-}" -le 2 ]' _ "$sum_a" "$el_a"
check "(a) the slow holder scans are charged to holders" \
  bash -c '[ "${1:-0}" -ge 2 ]' _ "$(field "$steps_a" holders)"
refute "(a) under the default bound no tree is slow" grep -q 'slow tree:' "$LOG_A"
refute "(a) the steps line is not on stdout" grep -q 'phase steps:' "$T/a.out"

# ─── (b) a slow tree ─────────────────────────────────────────────────────────

mkwt rm2
LOG_B="$T/b.log"
CC_WJ_ORDER=path CC_WJ_SLOW_TREE_SECS=0 wj "$LOG_B" --apply > "$T/b.out"
slow_b="$(lines "$LOG_B" | grep '^slow tree: ')"
check "(b) with the bound at 0 a slow tree line appears" test -n "$slow_b"
check "(b) every slow tree line names a basename, its seconds and its slowest step" \
  bash -c '[ -n "$1" ] && ! grep -Ev "^slow tree: wt-[a-z0-9]+ secs=[0-9]+ slowest=[a-z]+:[0-9]+$" <<<"$1"' _ "$slow_b"
refute "(b) and no slow tree line carries a /" grep -q / <<<"$slow_b"
same "(b) one line per examined tree" "$(grep -c . <<<"$slow_b")" \
  "$(lines "$LOG_B" | sed -n 's/^removal phase examined=\([0-9]*\) .*/\1/p')"
# Which step wins depends on the host's load, so the winner is not named, only its shape.
check "(b) the removed tree has its slow tree line, with a known step as slowest" \
  grep -Eq '^slow tree: wt-rm2 secs=[0-9]+ slowest=(status|fetch|landed|holders|idle|size|abandon|recheck|action|other):[0-9]+$' <<<"$slow_b"
check "(b) and the phase charged the slow holder scans to holders" \
  bash -c '[ "${1:-0}" -ge 1 ]' _ "$(field "$(lines "$LOG_B" | grep '^removal phase steps: ' | head -n 1)" holders)"

# ─── (c) a budget-exhausted phase ────────────────────────────────────────────

mkwt rm3
LOG_C="$T/c.log"; rc=0
CC_WJ_ORDER=path CC_WJ_SWEEP_BUDGET_SECONDS=1 wj "$LOG_C" --apply > "$T/c.out" || rc=$?
check "(c) the budget-cut run exits 0 and says so" bash -c '[ "$1" -eq 0 ] && grep -q "removal phase budget exhausted: budget=1s" "$2"' _ "$rc" "$T/c.out"
check "(c) the budget line is unchanged" bash -c 'grep "budget exhausted" "$1" | sed "s/^\[[^]]*\] //" | grep -Eq "$2"' _ "$LOG_C" "$BUDGET_RE"
same "(c) and the phase still writes exactly one steps line" "$(lines "$LOG_C" | grep -c '^removal phase steps: ')" 1
steps_c="$(lines "$LOG_C" | grep '^removal phase steps: ' | head -n 1)"
same "(c) trees= is the examined count" "$(sed -n 's/.* trees=\([0-9]*\) .*/\1/p' <<<"$steps_c")" \
  "$(lines "$LOG_C" | sed -n 's/^removal phase examined=\([0-9]*\) .*/\1/p')"
sum_c="$(stepsum "$steps_c")"; el_c="$(field "$steps_c" elapsed)"
check "(c) the step seconds add up to the phase's elapsed, within 2 s (sum=$sum_c elapsed=${el_c:-none})" \
  bash -c '[ -n "$2" ] && d=$(( $1 - $2 )) && [ "${d#-}" -le 2 ]' _ "$sum_c" "$el_c"

# ─── (d) the existing lines keep their format ───────────────────────────────

check "(d) the examined line of a whole run keeps its format" \
  bash -c 'grep "removal phase examined=" "$1" | sed "s/^\[[^]]*\] //" | grep -Eq "$2"' _ "$LOG_A" "$EXAMINED_RE"
check "(d) the examined line of a budget-cut run keeps its format" \
  bash -c 'grep "removal phase examined=" "$1" | sed "s/^\[[^]]*\] //" | grep -Eq "$2"' _ "$LOG_C" "$EXAMINED_RE"
# The holders line (the steps line's holders= split, tests/worktree-janitor-holder-scans.sh) is the one other.
same "(d) a whole run logs nothing new but its steps line and its holders line" \
  "$(lines "$LOG_A" | grep -Ev '^removal phase (steps: |examined=|holders: )' | grep -c 'phase')" 0
same "(d) a whole run logs exactly one holders line" \
  "$(lines "$LOG_A" | grep -c '^removal phase holders: ')" 1
same "(d) one holders line, right after the steps line" \
  "$(lines "$LOG_A" | grep -A1 '^removal phase steps: ' | sed -n 2p | grep -Ec '^removal phase holders: lsof=[0-9]+s claims=[0-9]+s inbound=[0-9]+s launchd=[0-9]+s$')" 1
check "(d) the stdout budget line keeps its tail" \
  grep -Eq 'removal phase budget exhausted: budget=1s elapsed=[0-9]+s unexamined=[0-9]+; kept them for the next sweep, which resumes after the last examined$' "$T/c.out"
LOG_T="$T/t.log"
CC_WJ_ORDER=path wj "$LOG_T" --trim-regenerable --apply > "$T/t.out"
check "(d) a trim phase writes its own steps line" bash -c 'sed "s/^\[[^]]*\] //" "$1" | grep -E "^trim phase steps: " | grep -Eq "$2"' _ "$LOG_T" "$STEPS_RE"
check "(d) and its examined line keeps its format" \
  bash -c 'sed "s/^\[[^]]*\] //" "$1" | grep -Eq "^trim phase examined=[0-9]+ unexamined=[0-9]+ cycle_left=\? cycle_runs=\?$"' _ "$LOG_T"

# ─── (e) kept before the status and holder reads (stima-api#13464) ──────────
#
# One repository with a tree of each kind, judged under real windows (idle 48 h, abandoned 168 h,
# abandon-archive 7 days, pushed-idle 72 h), on a fresh fixture per run. Pinned from the base's
# behaviour (WJ_SCRIPT=<the script at 0e347a8> passes every set assertion here): which trees are
# removed, which are kept and by which recheck. `between` is landed, clean and unheld, older than
# the idle window and younger than the abandoned one: removed at base, so the window the early
# question asks can be no longer than the idle window. New: the status read runs only for the trees
# that question did not keep, and the steps line counts it.
E_OLD=202001010000
E_MID="$(date -v-3d '+%Y%m%d%H%M' 2>/dev/null || date -d '3 days ago' '+%Y%m%d%H%M')"
e_age() { # <tree> <touch stamp>: the tree, its git HEAD and index, last changed then
  find "$1" "$(git -C "$1" rev-parse --absolute-git-dir)" -exec touch -t "$2" {} + 2>/dev/null
}
e_fixture() { # <dir>: build the repository and its trees under <dir>
  local d="$1" o="$1/origin.git" p="$1/primary" w="$1/wts" old_date
  old_date="$(date -v-10d '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || date -d '10 days ago' '+%Y-%m-%dT%H:%M:%S')"
  mkdir -p "$w"
  G init -q --bare "$o" -b main
  G clone -q "$o" "$p" 2>/dev/null
  printf '*.dat\nnode_modules/\n' > "$p/.gitignore"; echo init > "$p/README.md"
  G -C "$p" add README.md .gitignore; G -C "$p" commit -qm init; G -C "$p" push -q origin main
  # landed on the base
  for n in between clean aa-late-held held locked pinned wip fresh done-fresh deny-me; do
    G -C "$p" worktree add -q -b "e-$n" "$w/$n" main
  done
  echo scratch > "$w/wip/notes.txt"          # untracked: a wip snapshot can carry it
  echo trace > "$w/pinned/cache.dat"          # ignored and not rebuildable: pins the tree
  G -C "$p" worktree lock "$w/locked" --reason fixture
  printf 'head=%s\n' "$(git -C "$w/done-fresh" rev-parse HEAD)" > "$(git -C "$w/done-fresh" rev-parse --absolute-git-dir)/claude-task-done"
  # not landed
  for n in new mid mid-dirty pushed nopr; do
    G -C "$p" worktree add -q -b "e-$n" "$w/$n" main
    echo "$n" > "$w/$n/$n.txt"; G -C "$w/$n" add "$n.txt"
    GIT_COMMITTER_DATE="$old_date" G -C "$w/$n" commit -qm "work on $n" --date "$old_date"
  done
  echo half > "$w/mid-dirty/half.txt"
  G -C "$w/pushed" push -q origin e-pushed 2>/dev/null
  for n in clean aa-late-held held locked pinned wip deny-me pushed nopr; do e_age "$w/$n" "$E_OLD"; done
  for n in between mid mid-dirty; do e_age "$w/$n" "$E_MID"; done
  : # fresh, done-fresh and new keep the mtimes of now
}
ESTUBS="$T/stubs-e"; mkdir -p "$ESTUBS"
# lsof: `held` always has a process in it; `aa-late-held` only from the second machine-wide scan on,
# which is the recheck right before a removal. Every cwd scan is counted.
cat > "$ESTUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" -d cwd "*)
    echo x >> "$E_LSOF_CALLS"
    printf 'p1\nn/\np2\nn%s\n' "$E_HELD"
    [ "$(grep -c . "$E_LSOF_CALLS")" -lt 2 ] || printf 'p3\nn%s\n' "$E_LATE" ;;
  *) printf 'p1\nn/dev/null\n' ;;
esac
STUB
# git: each `status --porcelain --ignored` (the status read) is logged with the tree it reads.
cat > "$ESTUBS/git" <<STUB
#!/usr/bin/env bash
case " \$* " in *" status --porcelain --ignored "*)
  prev=""; for a in "\$@"; do [ "\$prev" = -C ] && printf '%s\n' "\${a##*/}" >> "\$E_STATUS_LOG"; prev="\$a"; done ;;
esac
exec "$(command -v git)" "\$@"
STUB
chmod +x "$ESTUBS"/*
e_run() { # <dir>: one apply run over the fixture in <dir>; stdout to <dir>/out, log to <dir>/log
  local d="$1"
  E_LSOF_CALLS="$d/lsof-calls" E_STATUS_LOG="$d/status-reads" E_HELD="$d/wts/held" E_LATE="$d/wts/aa-late-held" \
  CC_WJ_LOG="$d/log" CC_WJ_STATE_DIR="$d/state" CC_WJ_ARCHIVE_DIR="$d/archive" CC_WJ_SPOTCHECK_LOG="$d/spot.log" \
  CC_WJ_IDLE_HOURS=48 CC_WJ_ABANDON_HOURS=168 CC_WJ_ABANDON_DAYS=7 CC_WJ_PUSHED_IDLE_HOURS=72 \
  CC_WJ_RECLAIM_PUSHED=1 CC_WJ_DENY_NAMES=deny-me CC_WJ_ORDER=path \
    PATH="$ESTUBS:$STUBS:$PATH" bash "$WJ" --repo "$d/primary" --apply > "$d/out" 2>&1
}
e_class() { # <dir> <tree>: the classification printed for it
  awk -v w="  WORKTREE  $1/wts/$2" '$0 == w { f = 1; next } f && /^    classification: / { sub(/^    classification: /, ""); print; exit }' "$1/out"
}
E="$T/e"; mkdir -p "$E"
e_fixture "$E"
: > "$E/lsof-calls"; : > "$E/status-reads"
e_rc=0; e_run "$E" || e_rc=$?
check "(e) the apply run exits 0" test "$e_rc" -eq 0
e_removed=""; e_kept=""
for n in aa-late-held between clean deny-me done-fresh fresh held locked mid mid-dirty new nopr pinned pushed wip; do
  if [ -e "$E/wts/$n" ]; then e_kept="$e_kept $n"; else e_removed="$e_removed $n"; fi
done
same "(e) the removed set is the base's" "$e_removed" " between clean done-fresh pushed wip"
same "(e) a landed tree idle past 48 h but not 168 h is removed" "$(e_class "$E" between)" "REMOVABLE"
same "(e) the kept set is the base's" "$e_kept" " aa-late-held deny-me fresh held locked mid mid-dirty new nopr pinned"
same "(e) an accepted task is removed though changed just now (its window is none)" "$(e_class "$E" done-fresh)" "REMOVABLE"
same "(e) the deny list keeps with the same reason" "$(e_class "$E" deny-me)" "KEEP(deny-listed:deny-me)"
same "(e) a held tree is still kept as active" "$(e_class "$E" held)" "KEEP(active-session)"
same "(e) a locked tree is still kept as locked" "$(e_class "$E" locked)" "KEEP(locked)"
same "(e) an ignored file that is not rebuildable still keeps its tree" "$(e_class "$E" pinned)" "KEEP(unrebuildable=1)"
same "(e) an unlanded tree idle past 168 h, with no pull request known, is kept as before" "$(e_class "$E" nopr)" "KEEP(unlanded)"
# abandon-archive (shadow) still judges it, and only it: what the rule on probation logs is unchanged.
same "(e) abandon-archive's shadow logs the same one tree" \
  "$(grep -o 'WOULD-ARCHIVE-RECLAIM [^ ]*' "$E/spot.log" 2>/dev/null | sed 's|.*/||' | tr '\n' ' ')" "nopr "
# The recheck right before a removal: `aa-late-held` passed every gate on the sweep's scans and is
# held only on the fresh scan the recheck takes, so it is kept by the recheck.
check "(e) the recheck kept the tree entered between the scan and the removal" \
  bash -c 'awk -v w="  WORKTREE  $2" '"'"'$0 == w { f = 1; next } f && /^  WORKTREE  / { exit } f'"'"' "$1" |
    grep -q "→ kept: it was entered or changed between the scan and the removal"' _ "$E/out" "$E/wts/aa-late-held"
same "(e) a fresh machine-wide holder scan for every removal candidate (1 + 5 removed + 1 kept by the recheck)" \
  "$(grep -c . "$E/lsof-calls")" 7
# What is new: the status read only where it can change the decision.
e_status="$(sort -u "$E/status-reads" | tr '\n' ' ')"
same "(e) the status was read only for the trees the idle question did not keep" \
  "$e_status" "aa-late-held between clean done-fresh held locked mid mid-dirty nopr pinned pushed wip "
for n in fresh new deny-me; do
  refute "(e) no status read for $n" grep -qx "$n" "$E/status-reads"
done
same "(e) a tree changed just now is kept before the reads" "$(e_class "$E" fresh)" "KEEP(recent-activity)"
same "(e) an unlanded tree changed just now likewise" "$(e_class "$E" new)" "KEEP(recent-activity)"
same "(e) an unlanded tree changed 3 days ago is idle there, read, and kept as unlanded as before" "$(e_class "$E" mid)" "KEEP(unlanded)"
same "(e) and so is a dirty one" "$(e_class "$E" mid-dirty)" "KEEP(unlanded)"
steps_e="$(lines "$E/log" | grep '^removal phase steps: ' | head -n 1)"
same "(e) the steps line counts the trees whose status was read" "$(sed -n 's/.* status_trees=\([0-9]*\) .*/\1/p' <<<"$steps_e")" 12
# Every tree read reaches a holder step but pinned, whose unrebuildable file keeps it first.
same "(e) and the trees any holder step ran for" "$(sed -n 's/.* holders_trees=\([0-9]*\)$/\1/p' <<<"$steps_e")" 11
same "(e) of 15 examined" "$(sed -n 's/.* trees=\([0-9]*\) .*/\1/p' <<<"$steps_e")" 15

# ─── (f) abandon-archive's window below the idle window ─────────────────────
#
# CC_WJ_ABANDON_DAYS=1 is a valid configuration (any whole number of days from 1) and puts the
# abandon-archive window (24 h) below the idle window (48 h). With the rule promoted, an unlanded
# tree whose files are 30 h old is removed by it at base; one changed 12 h ago is kept.
F="$T/f"; mkdir -p "$F/wts"
f_old_date="$(date -v-10d '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || date -d '10 days ago' '+%Y-%m-%dT%H:%M:%S')"
G init -q --bare "$F/origin.git" -b main
G clone -q "$F/origin.git" "$F/primary" 2>/dev/null
echo init > "$F/primary/README.md"; G -C "$F/primary" add README.md; G -C "$F/primary" commit -qm init
G -C "$F/primary" push -q origin main
for n in aban30 aban12; do
  G -C "$F/primary" worktree add -q -b "f-$n" "$F/wts/$n" main
  echo "$n" > "$F/wts/$n/$n.txt"; G -C "$F/wts/$n" add "$n.txt"
  GIT_COMMITTER_DATE="$f_old_date" G -C "$F/wts/$n" commit -qm "work on $n" --date "$f_old_date"
done
e_age "$F/wts/aban30" "$(date -v-30H '+%Y%m%d%H%M' 2>/dev/null || date -d '30 hours ago' '+%Y%m%d%H%M')"
e_age "$F/wts/aban12" "$(date -v-12H '+%Y%m%d%H%M' 2>/dev/null || date -d '12 hours ago' '+%Y%m%d%H%M')"
: > "$F/lsof-calls"; : > "$F/status-reads"
f_rc=0
E_LSOF_CALLS="$F/lsof-calls" E_STATUS_LOG="$F/status-reads" E_HELD="$F/none" E_LATE="$F/none" \
CC_WJ_LOG="$F/log" CC_WJ_STATE_DIR="$F/state" CC_WJ_ARCHIVE_DIR="$F/archive" CC_WJ_SPOTCHECK_LOG="$F/spot.log" \
CC_WJ_IDLE_HOURS=48 CC_WJ_ABANDON_HOURS=168 CC_WJ_ABANDON_DAYS=1 CC_WJ_PROMOTED_RULES=abandon-archive \
CC_WJ_ORDER=path PATH="$ESTUBS:$STUBS:$PATH" bash "$WJ" --repo "$F/primary" --apply > "$F/out" 2>&1 || f_rc=$?
check "(f) the apply run exits 0" test "$f_rc" -eq 0
check "(f) the tree idle past the 24 h abandon window, not the 48 h idle window, is removed" test ! -e "$F/wts/aban30"
check "(f) the tree changed within 24 h is kept" test -d "$F/wts/aban12"
same "(f) and kept before its status read" "$(awk -v w="  WORKTREE  $F/wts/aban12" '$0 == w { f = 1; next } f && /^    classification: / { sub(/^    classification: /, ""); print; exit }' "$F/out")" "KEEP(recent-activity)"

if [ "$failures" -eq 0 ]; then echo "# all passed"; else echo "# $failures failed"; fi
[ "$failures" -eq 0 ]
