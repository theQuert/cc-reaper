#!/usr/bin/env bash
# worktree-janitor: the machine-wide holder scans and the steps line's holders split (stima-api#13464).
#   (a) Five clean trees every gate of the inventory would remove, each kept right before its removal
#       by a node_modules link made after the sweep's first scan, are all kept; the number of lsof
#       listings the run took is printed (each such tree still costs one cwd and one open listing).
#   (b) A holder that appears after the sweep's first scan keeps the tree; a tree nobody holds is
#       removed, and its cwd and open listings are taken after the session questions asked again
#       before its removal.
#   (c) A holder scan that fails or times out, at the start or right before a removal, removes nothing.
#   (d) The steps line keeps its format; `<phase> phase holders:` splits its holders= into
#       lsof/claims/inbound/launchd and adds up to it; a slow tree whose slowest step is holders is
#       split the same way.
#   (e) A file written into a tree while the holder scan right before its removal runs keeps it: the
#       content and idle questions are asked after that scan. Taking the scan after them instead (so a
#       tree they keep would cost no scan) would remove this tree.
# Real git repositories and a local bare "origin"; lsof, gh, pgrep and osascript are stubs.
# TAP-style; set WJ_SCRIPT to test another copy of the janitor.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py  # the real runner reaps real VMs (stima-api#8631)

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"
failures=0
ok() { printf 'ok - %s\n' "$1"; }
nok() { printf 'not ok - %s\n' "$1"; failures=$((failures + 1)); }
check() { local name=$1; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else nok "$name"; fi; }
same() { if [ "$2" = "$3" ]; then ok "$1"; else nok "$1 (got '$2', want '$3')"; fi; }

T="$(cd "$(mktemp -d)" && pwd -P)"
[ -n "${WJ_KEEP_TMP:-}" ] || trap 'rm -rf "$T"' EXIT
[ -z "${WJ_KEEP_TMP:-}" ] || echo "# kept: $T"
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
REAL_GIT="$(command -v git)"
G() { "$REAL_GIT" -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

# <name>: a repository with a landed base; its worktrees go under $T/<name>/wts.
mkrepo() {
  local r="$T/$1"
  mkdir -p "$r/wts"
  G init -q --bare "$r/origin.git" -b main
  G clone -q "$r/origin.git" "$r/primary" 2>/dev/null
  printf 'node_modules/\n' > "$r/primary/.gitignore"
  echo init > "$r/primary/README.md"
  G -C "$r/primary" add README.md .gitignore
  G -C "$r/primary" commit -qm init
  G -C "$r/primary" push -q origin main
}
mkwt() { G -C "$T/$1/primary" worktree add -q -b "$2" "$T/$1/wts/wt-$2" main; }  # <repo> <name>: clean, landed

# The lsof stub. A machine-wide listing (no +D, no -p) is counted in $LSOF_CALLS and, when $TRACE is
# set, noted there; `-d cwd` prints `p1 n/`, every other listing prints $LSOF_OPEN. The Nth listing
# fails when N is in $LSOF_FAIL_AT (space separated), and from $LSOF_SLOW_FROM on it sleeps 3 s. A
# `+D` listing (the Codex lock registry, read by every session scan) runs $ON_LOCKS from its second
# call on, with LOCKS_N its number: the session scans taken right before each removal.
STUBS="$T/stubs"; mkdir -p "$STUBS"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
cat > "$STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" +D "*)
    echo x >> "$LSOF_LOCKS"
    LOCKS_N="$(wc -l < "$LSOF_LOCKS" | tr -d ' ')"
    if [ -n "${ON_LOCKS:-}" ] && [ "$LOCKS_N" -ge 2 ]; then eval "$ON_LOCKS" >/dev/null 2>&1; fi
    exit 1 ;;
  *" -p "*) exit 1 ;;
esac
echo "$*" >> "$LSOF_CALLS"
n="$(wc -l < "$LSOF_CALLS" | tr -d ' ')"
[ -z "${TRACE:-}" ] || echo "lsof $n" >> "$TRACE"
case " ${LSOF_FAIL_AT:-} " in *" $n "*) exit 1 ;; esac
if [ -n "${LSOF_SLOW_FROM:-}" ] && [ "$n" -ge "$LSOF_SLOW_FROM" ]; then sleep 3; fi
[ -z "${LSOF_SLEEP:-}" ] || sleep "$LSOF_SLEEP"
case " $* " in
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *) cat "$LSOF_OPEN" ;;
esac
exit 0
STUB
chmod +x "$STUBS"/*

STATE="$T/state"; mkdir -p "$STATE"
export CC_WJ_CONFIG="$T/no-config" CC_WJ_ROOT="$T/no-root" CC_WJ_STATE_DIR="$STATE"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_CLAUDE_SESSIONS="$T/no-sessions" CC_WJ_CLAUDE_PROJECTS="$T/no-projects"
export CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite"
export CC_WJ_ARCHIVE_DIR="$T/no-archive" CC_WJ_RECLAIM_PUSHED=0
export CC_WJ_LAUNCHAGENTS_DIRS="$T/no-launchagents" CC_WJ_LAUNCHD_DIRS="$T/no-launchd" CC_WJ_SPOTCHECK_LOG="$T/spot.log"
export CC_WJ_GROWTH_TARGETS="$T/no-targets" CC_WJ_GROWTH_SAMPLES="$T/no-samples" CC_WJ_ORDER=path
unset CC_WJ_NEW_RULES_MODE CC_WJ_SWEEP_BUDGET_SECONDS CC_WJ_SLOW_TREE_SECS CC_DJ_STATE_DIR CC_DJ_GROWTH_TARGETS
unset CC_WJ_RECHECK_FRESH_SECONDS CC_WJ_LSOF_TIMEOUT_SECONDS CC_WJ_INBOUND_RESCAN_SECS
# An empty Codex lock registry: every session scan lists it with one `lsof +D`.
export CC_WJ_CODEX_LOCKS="$T/codex-locks"; mkdir -p "$CC_WJ_CODEX_LOCKS"

# <case> <repo> [path prefix]: one apply run with fresh counters; the output is $T/<case>.out.
run() {
  local c=$1 r=$2 pre=${3:-}
  export LSOF_CALLS="$T/$c.calls" LSOF_LOCKS="$T/$c.locks" LSOF_OPEN="$T/$c.open"
  : > "$LSOF_CALLS"; : > "$LSOF_LOCKS"; [ -f "$LSOF_OPEN" ] || printf 'p1\nn/dev/null\n' > "$LSOF_OPEN"
  CC_WJ_LOG="$T/$c.log" PATH="$pre${pre:+:}$STUBS:$PATH" bash "$WJ" --repo "$T/$r/primary" --apply > "$T/$c.out" 2>&1
}
calls() { wc -l < "$LSOF_CALLS" | tr -d ' '; }

# ─── (a) a kept tree costs no holder scan ──────────────────────────────────────

mkrepo a
for k in 1 2 3 4 5; do mkwt a "k$k"; done
mkwt a helper; echo wip > "$T/a/wts/wt-helper/wip.txt"   # dirty: kept before any holder question
# Made while the session scan right before a tree's removal runs (the first removal's is the second
# scan): a link from the helper into that tree, so each is kept by the inbound question asked again
# before its removal, and none earlier.
ON_LOCKS="k=\$((LOCKS_N - 1)); mkdir -p '$T/a/wts/wt-helper/p'\$k; ln -s '$T/a/wts/wt-k'\$k '$T/a/wts/wt-helper/p'\$k/node_modules" \
  CC_WJ_INBOUND_RESCAN_SECS=0 CC_WJ_RECHECK_FRESH_SECONDS=0 run a a
n_a="$(calls)"
echo "# (a) machine-wide lsof listings: $n_a for 5 trees kept right before their removal"
check "(a) every clean tree was a removal candidate" \
  bash -c '[ "$(grep -c "classification: REMOVABLE" "$1")" -eq 5 ]' _ "$T/a.out"
check "(a) and each was kept by the link made after the first scan" \
  bash -c '[ "$(grep -c "→ kept: inbound-symlink:" "$1")" -eq 5 ] && for k in 1 2 3 4 5; do [ -d "$2/wt-k$k" ] || exit 1; done' \
    _ "$T/a.out" "$T/a/wts"

# ─── (b) the holder scan that decides a removal is the last question ──────────

mkrepo b
mkwt b entered; mkwt b rmok
printf 'p1\nn/dev/null\n' > "$T/b.open"
# The holder of wt-entered is in every listing from the third on, the first after the sweep's scan.
mkdir -p "$T/b-stub-pre"
cat > "$T/b-stub-pre/lsof" <<STUB
#!/usr/bin/env bash
case " \$* " in
  *" +D "*) echo locks >> "\$TRACE" ;;
  *" -p "*) ;;
  *) [ "\$(wc -l < "\$LSOF_CALLS")" -lt 2 ] ||
       grep -q 'wt-entered/' "\$LSOF_OPEN" || printf 'p4343\nn%s/x.log\n' "$T/b/wts/wt-entered" >> "\$LSOF_OPEN" ;;
esac
exec "$STUBS/lsof" "\$@"
STUB
chmod +x "$T/b-stub-pre/lsof"
export TRACE="$T/b.trace"; : > "$TRACE"
CC_WJ_RECHECK_FRESH_SECONDS=0 run b b "$T/b-stub-pre"
unset TRACE
check "(b) both trees were removal candidates" \
  bash -c '[ "$(grep -c "classification: REMOVABLE" "$1")" -eq 2 ]' _ "$T/b.out"
check "(b) a holder that appears after the sweep's first scan keeps the tree" \
  bash -c '[ -d "$1" ] && grep -q "entered or changed between the scan and the removal" "$2"' _ "$T/b/wts/wt-entered" "$T/b.out"
check "(b) a tree nobody holds is still removed" bash -c '[ ! -e "$1" ]' _ "$T/b/wts/wt-rmok"
# Trace: the sweep's session scan, then per removal its session scan and then its two listings.
same "(b) each removal's listings follow its session scan" "$(tr '\n' ' ' < "$T/b.trace")" \
  "lsof 1 lsof 2 locks locks lsof 3 lsof 4 locks lsof 5 lsof 6 "

# ─── (c) a failed or timed-out holder scan removes nothing ─────────────────────

mkrepo c
mkwt c one; mkwt c two
for spec in "c1:1:the sweep's first cwd listing fails" "c2:2:the sweep's first open listing fails" \
            "c3:3:the cwd listing right before the removal fails" "c4:4:the open listing right before the removal fails"; do
  c="${spec%%:*}"; rest="${spec#*:}"; at="${rest%%:*}"; why="${rest#*:}"
  LSOF_FAIL_AT="$at" run "$c" c
  check "(c) $why: no tree is removed" \
    bash -c '[ -d "$1/wt-one" ] && [ -d "$1/wt-two" ] && ! grep -q "→ removed" "$2"' _ "$T/c/wts" "$T/$c.out"
done
check "(c) a failure right before the removal says so" grep -q "the process scan failed right before removal" "$T/c3.out"
# Both attempts of the listing right before the removal outlast a 1 s bound.
CC_WJ_LSOF_TIMEOUT_SECONDS=1 LSOF_SLOW_FROM=3 run c5 c
check "(c) a timed-out listing right before the removal: no tree is removed" \
  bash -c '[ -d "$1/wt-one" ] && [ -d "$1/wt-two" ] && grep -q "the process scan failed right before removal" "$2" && ! grep -q "→ removed" "$2"' \
    _ "$T/c/wts" "$T/c5.out"

# ─── (d) the steps line and the holders split ──────────────────────────────────

mkrepo d
mkwt d gone
LSOF_SLEEP=1.2 CC_WJ_SLOW_TREE_SECS=0 run d d
lines() { sed 's/^\[[^]]*\] //' "$1"; }
field() { sed -n "s/.* $2=\\([0-9]*\\)s\\{0,1\\}\\( .*\\)\\{0,1\\}\$/\\1/p" <<<"$1"; }
STEPS_RE='^(removal|trim) phase steps: status=[0-9]+s fetch=[0-9]+s landed=[0-9]+s holders=[0-9]+s idle=[0-9]+s size=[0-9]+s abandon=[0-9]+s recheck=[0-9]+s action=[0-9]+s other=[0-9]+s trees=[0-9]+ elapsed=[0-9]+s status_trees=[0-9]+ holders_trees=[0-9]+$'
HOLD_RE='^removal phase holders: lsof=[0-9]+s claims=[0-9]+s inbound=[0-9]+s launchd=[0-9]+s$'
steps_d="$(lines "$T/d.log" | grep '^removal phase steps: ' | head -n 1)"
hold_d="$(lines "$T/d.log" | grep '^removal phase holders: ' | head -n 1)"
check "(d) the tree is removed" bash -c '[ ! -e "$1" ]' _ "$T/d/wts/wt-gone"
check "(d) the steps line is in its documented format" grep -Eq "$STEPS_RE" <<<"$steps_d"
check "(d) the holders line follows it, in its format" grep -Eq "$HOLD_RE" <<<"$hold_d"
sum_d=none
if grep -Eq "$HOLD_RE" <<<"$hold_d"; then
  sum_d=$(( $(field "$hold_d" lsof) + $(field "$hold_d" claims) + $(field "$hold_d" inbound) + $(field "$hold_d" launchd) ))
fi
same "(d) its parts add up to holders=" "$sum_d" "$(field "$steps_d" holders)"
check "(d) the four slow listings are charged to lsof" bash -c '[ "${1:-0}" -ge 4 ]' _ "$(field "$hold_d" lsof)"
slow_d="$(lines "$T/d.log" | grep '^slow tree: wt-gone ' | head -n 1)"
check "(d) the slow tree line is unchanged in form" \
  grep -Eq '^slow tree: wt-gone secs=[0-9]+ slowest=(status|fetch|landed|holders|idle|size|abandon|recheck|action|other):[0-9]+$' <<<"$slow_d"
check "(d) and a tree whose slowest step is holders is split the same way" \
  bash -c 'case "$1" in *slowest=holders:*) grep -Eq "^slow tree holders: wt-gone lsof=[0-9]+ claims=[0-9]+ inbound=[0-9]+ launchd=[0-9]+$" <<<"$2" ;; *) exit 0 ;; esac' \
    _ "$slow_d" "$(lines "$T/d.log" | grep '^slow tree holders: wt-gone ' | head -n 1)"

# ─── (e) a write during the pre-removal scan is seen by the questions after it ──

mkrepo e
mkwt e written
gd_e="$("$REAL_GIT" -C "$T/e/wts/wt-written" rev-parse --absolute-git-dir)"
find -H "$T/e/wts/wt-written" "$gd_e" -exec touch -h -t 202001010000 {} + 2>/dev/null   # idle for years
mkdir -p "$T/e-stub"
cat > "$T/e-stub/lsof" <<STUB
#!/usr/bin/env bash
case " \$* " in
  *" +D "*|*" -p "*) ;;
  *) [ "\$(wc -l < "\$LSOF_CALLS")" -ne 2 ] || echo edit > "$T/e/wts/wt-written/new.txt" ;;
esac
exec "$STUBS/lsof" "\$@"
STUB
chmod +x "$T/e-stub/lsof"
CC_WJ_IDLE_HOURS=1 run e e "$T/e-stub"
check "(e) the tree was a removal candidate" grep -q "classification: REMOVABLE" "$T/e.out"
check "(e) the file was written during the listing right before its removal" test -e "$T/e/wts/wt-written/new.txt"
check "(e) and the tree is kept" \
  bash -c '[ -d "$1" ] && grep -q "entered or changed between the scan and the removal" "$2"' _ "$T/e/wts/wt-written" "$T/e.out"

# ─── (f) the timer sourced from bash 3.2 and from zsh ─────────────────────────
#
# Installed runs are bash (macOS /bin/bash 3.2); zsh only sources the file. Both must charge the
# sub-steps to holders and write the two lines.
tm_lines() { # <shell>
  CC_WJ_LOG="$T/f-$1.log" "$1" -c 'source "$1" >/dev/null 2>&1
    _cc_wj_tm_reset 1; _cc_wj_tm_tree /x/wt-f
    _cc_wj_tm hold_lsof; sleep 1.1; _cc_wj_tm hold_claims; sleep 1.1; _cc_wj_tm hold_inbound; sleep 1.1
    _cc_wj_tm hold_launchd; sleep 1.1; _cc_wj_tm other
    CC_WJ_SLOW_TREE_SECS=0; _CC_WJ_TM_SLOW=0; _cc_wj_tm_summary removal 5' _ "$WJ" >/dev/null 2>&1
  sed 's/^\[[^]]*\] //' "$T/f-$1.log"
}
for sh in /bin/bash zsh; do
  command -v "$sh" >/dev/null 2>&1 || { ok "(f) $sh not installed, skipped"; continue; }
  out_f="$(tm_lines "$sh")"
  st_f="$(grep '^removal phase steps: ' <<<"$out_f")"; ho_f="$(grep '^removal phase holders: ' <<<"$out_f")"
  check "(f) $sh: the steps line is in its documented format" grep -Eq "$STEPS_RE" <<<"$st_f"
  check "(f) $sh: the holders line is in its format" grep -Eq "$HOLD_RE" <<<"$ho_f"
  sum_f=none
  if grep -Eq "$HOLD_RE" <<<"$ho_f"; then
    sum_f=$(( $(field "$ho_f" lsof) + $(field "$ho_f" claims) + $(field "$ho_f" inbound) + $(field "$ho_f" launchd) ))
  fi
  same "(f) $sh: its parts add up to holders=" "$sum_f" "$(field "$st_f" holders)"
  check "(f) $sh: each part got its seconds and holders_trees counts the tree" \
    bash -c 'for k in lsof claims inbound launchd; do v="$(sed -n "s/.* $k=\([0-9]*\)s.*/\1/p" <<<"$1")"; [ "${v:-0}" -ge 1 ] || exit 1; done
             grep -q " holders_trees=1$" <<<"$2"' _ "$ho_f" "$st_f"
  check "(f) $sh: the slow tree is split" grep -Eq '^slow tree holders: wt-f lsof=[0-9]+ claims=[0-9]+ inbound=[0-9]+ launchd=[0-9]+$' <<<"$out_f"
done

if [ "$failures" -eq 0 ]; then echo "# all passed"; exit 0; fi
echo "# $failures failed"; exit 1
