#!/usr/bin/env bash
# worktree-janitor: per-phase step timing (stima-api#13464). Measurement only.
#   An apply phase logs one `<phase> phase steps:` line, on the normal end and on the budget-exhausted
#   end, whose step seconds add up to the phase's elapsed and whose trees= is the examined count. A
#   tree at or over CC_WJ_SLOW_TREE_SECS gets one `slow tree:` line naming its basename only. The
#   existing phase lines keep their exact format.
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
STEPS_RE='^(removal|trim) phase steps: status=[0-9]+s fetch=[0-9]+s landed=[0-9]+s holders=[0-9]+s idle=[0-9]+s size=[0-9]+s abandon=[0-9]+s recheck=[0-9]+s action=[0-9]+s other=[0-9]+s trees=[0-9]+ elapsed=[0-9]+s$'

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
same "(d) a whole run logs nothing new but its steps line" \
  "$(lines "$LOG_A" | grep -Ev '^removal phase (steps|examined)=?' | grep -c 'phase')" 0
check "(d) the stdout budget line keeps its tail" \
  grep -Eq 'removal phase budget exhausted: budget=1s elapsed=[0-9]+s unexamined=[0-9]+; kept them for the next sweep, which resumes after the last examined$' "$T/c.out"
LOG_T="$T/t.log"
CC_WJ_ORDER=path wj "$LOG_T" --trim-regenerable --apply > "$T/t.out"
check "(d) a trim phase writes its own steps line" bash -c 'sed "s/^\[[^]]*\] //" "$1" | grep -E "^trim phase steps: " | grep -Eq "$2"' _ "$LOG_T" "$STEPS_RE"
check "(d) and its examined line keeps its format" \
  bash -c 'sed "s/^\[[^]]*\] //" "$1" | grep -Eq "^trim phase examined=[0-9]+ unexamined=[0-9]+ cycle_left=\? cycle_runs=\?$"' _ "$LOG_T"

if [ "$failures" -eq 0 ]; then echo "# all passed"; else echo "# $failures failed"; fi
[ "$failures" -eq 0 ]
