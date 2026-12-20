#!/usr/bin/env bash
# worktree-janitor: a sweep asks each harness transcript for its claims once, not once per tree (stima-api#13464).
#   (a) Seven clean, landed, idle trees, asked in path order: wt-a is a live Claude session's cwd, wt-f is
#       named by a structured tool call of a live session, wt-g by a tool call of a recent (not live)
#       session; nine other recent sessions name none of them. a, f and g are kept with their claim; b to e
#       are removable. b is asked first, so f and g are answered from the projections b's questions made.
#       The same decisions in a report run and in an apply run.
#   (b) Each transcript is parsed once per session scan: 12 in a report run, 24 in an apply run (the
#       removals' fresh scan is a second snapshot), and the parse is made by the one-pass process, so the
#       per-transcript check (its cache key, the projection's identity, the search) never runs here. It ran
#       once per transcript per candidate tree before #223: 61 and 110 here, and on the Mac mini 368 recent
#       transcripts cost about 7 s per tree (13 s in the background sweep); after #223 once per transcript per
#       session scan, 12 and 24, all paid by the first tree asked (worktree-janitor-claims-first-tree.sh).
#   (c) The one-pass answer is only a shortcut: anything it cannot be sure of (a transcript that changed
#       since its projection, a .fatal or .unsafe projection, a missing or unreadable transcript, a path or
#       cache key named twice, an unknown harness, no snapshot directory) is left to the per-transcript
#       check, which answers as before.
# Real git repositories and a local bare "origin"; lsof, gh, pgrep and osascript are stubs; cksum is wrapped
# to count the per-transcript checks. TAP-style; set WJ_SCRIPT to test another copy of the janitor.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py  # the real runner reaps real VMs (stima-api#8631)

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"
failures=0
ok() { printf 'ok - %s\n' "$1"; }
nok() { printf 'not ok - %s\n' "$1"; failures=$((failures + 1)); }
same() { if [ "$2" = "$3" ]; then ok "$1"; else nok "$1 (got '$2', want '$3')"; fi; }

T="$(cd "$(mktemp -d)" && pwd -P)"
PIDS=""
cleanup() { local p; for p in $PIDS; do kill "$p" 2>/dev/null; done; [ -n "${WJ_KEEP_TMP:-}" ] || rm -rf "$T"; }
trap cleanup EXIT
[ -z "${WJ_KEEP_TMP:-}" ] || echo "# kept: $T"
export HOME="$T/home"; mkdir -p "$HOME"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
REAL_GIT="$(command -v git)"
G() { "$REAL_GIT" -c user.name=Fixture -c user.email=fixture@example.com "$@"; }

STUBS="$T/stubs"; mkdir -p "$STUBS"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS/osascript"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/pgrep"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUBS/gh"
cat > "$STUBS/lsof" <<'STUB'
#!/usr/bin/env bash
case " $* " in
  *" +D "*|*" -p "*) exit 1 ;;
  *" -d cwd "*) printf 'p1\nn/\n' ;;
  *) printf 'p1\nn/dev/null\n' ;;
esac
exit 0
STUB
# The per-transcript check names its cache shard by `printf '<mode>\t<transcript>' | cksum`; nothing else
# the janitor sums starts with a claim mode. Each such sum is counted in $CKSUM_CLAIMS.
REAL_CKSUM="$(command -v cksum)"
cat > "$STUBS/cksum" <<STUB
#!/usr/bin/env bash
in="\$(mktemp "\${TMPDIR:-/tmp}/cc-wj-cksum.XXXXXX")" || exit 2
cat > "\$in"
if [ -n "\${CKSUM_CLAIMS:-}" ] && LC_ALL=C grep -Eq \$'^(claude|codex)-claim\t' "\$in"; then echo x >> "\$CKSUM_CLAIMS"; fi
"$REAL_CKSUM" "\$@" < "\$in"; rc=\$?
rm -f "\$in"; exit \$rc
STUB
chmod +x "$STUBS"/*

export CC_WJ_CONFIG="$T/no-config" CC_WJ_ROOT="$T/no-root"
export CC_WJ_NOTIFY_MIN_GB=0 CC_WJ_COOLDOWN_SECS=0 CC_WJ_IDLE_HOURS=0 CC_WJ_PRESSURE_FREE_GB=off
export CC_WJ_SESSION_GRACE_HOURS=24 CC_WJ_RECHECK_FRESH_SECONDS=600
export CC_WJ_CODEX_STATE_DB="$T/no-codex.sqlite" CC_WJ_CODEX_SESSIONS="$T/no-codex-sessions"
export CC_WJ_ARCHIVE_DIR="$T/no-archive" CC_WJ_RECLAIM_PUSHED=0
export CC_WJ_LAUNCHAGENTS_DIRS="$T/no-launchagents" CC_WJ_LAUNCHD_DIRS="$T/no-launchd" CC_WJ_SPOTCHECK_LOG="$T/spot.log"
export CC_WJ_GROWTH_TARGETS="$T/no-targets" CC_WJ_GROWTH_SAMPLES="$T/no-samples" CC_WJ_ORDER=path
export CC_WJ_CODEX_LOCKS="$T/codex-locks"; mkdir -p "$CC_WJ_CODEX_LOCKS"
unset CC_WJ_NEW_RULES_MODE CC_WJ_SWEEP_BUDGET_SECONDS CC_WJ_SLOW_TREE_SECS CC_DJ_STATE_DIR CC_DJ_GROWTH_TARGETS
unset CC_WJ_LSOF_TIMEOUT_SECONDS CC_WJ_INBOUND_RESCAN_SECS CC_WJ_TRANSCRIPT_INDEX_DIR CC_WJ_TRANSCRIPT_CACHE_DIR
unset CODEX_THREAD_ID CLAUDE_CODE_SESSION_ID

# One Claude transcript line: a user turn, or an assistant turn whose one tool call runs `ls <path>`.
user_line() { printf '{"type":"user","cwd":"%s","message":{"role":"user","content":"go on"}}\n' "$1"; }
tool_line() {
  printf '{"type":"assistant","cwd":"%s","message":{"role":"assistant","content":[{"type":"tool_use","name":"Bash","input":{"command":"ls %s"}}]}}\n' "$1" "$2"
}

# <case>: a repository with seven landed worktrees wt-a..wt-g, two live Claude sessions and ten recent ones.
fixture() {
  local c="$1" r="$T/$1" k sid pid i
  mkdir -p "$r/wts" "$r/sessions" "$r/projects/p"
  G init -q --bare "$r/origin.git" -b main
  G clone -q "$r/origin.git" "$r/primary" 2>/dev/null
  echo init > "$r/primary/README.md"
  G -C "$r/primary" add README.md
  G -C "$r/primary" commit -qm init
  G -C "$r/primary" push -q origin main
  for k in a b c d e f g; do G -C "$r/primary" worktree add -q -b "$k" "$r/wts/wt-$k" main; done
  # Live: a process whose command line carries its session id, and its record.
  for k in 1 2; do
    sid="1111111$k-2222-4333-8444-555555555555"
    # Started from a subshell, so the test shell does not report the kill at its exit.
    pid="$(python3 -c 'import time; time.sleep(300)' "$sid" </dev/null >/dev/null 2>&1 & echo $!)"
    PIDS="$PIDS $pid"
    if [ "$k" = 1 ]; then
      printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$pid" "$sid" "$r/wts/wt-a" > "$r/sessions/$pid.json"
      { user_line "$r/wts/wt-a"; tool_line "$r/wts/wt-a" /usr; } > "$r/projects/p/$sid.jsonl"
    else
      printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$pid" "$sid" "$r/primary" > "$r/sessions/$pid.json"
      { user_line "$r/primary"; tool_line "$r/primary" "$r/wts/wt-f"; } > "$r/projects/p/$sid.jsonl"
    fi
  done
  # Recent, not live: one names wt-g, nine name a path outside every tree.
  { user_line "$r/primary"; tool_line "$r/primary" "$r/wts/wt-g/src"; } > "$r/projects/p/33333333-2222-4333-8444-555555555555.jsonl"
  for i in 1 2 3 4 5 6 7 8 9; do
    { user_line "$r/primary"; tool_line "$r/primary" "/elsewhere/$i"; } > "$r/projects/p/4444444$i-2222-4333-8444-555555555555.jsonl"
  done
}

# <case> [--apply]: one run with fresh counters; the output is $T/<case>.out.
run() {
  local c="$1" r="$T/$1"; shift
  export CKSUM_CLAIMS="$T/$c.cksum" CC_WJ_TRANSCRIPT_QUERY_TRACE="$T/$c.query"
  : > "$CKSUM_CLAIMS"; : > "$CC_WJ_TRANSCRIPT_QUERY_TRACE"
  CC_WJ_LOG="$T/$c.log" CC_WJ_STATE_DIR="$T/$c.state" \
    CC_WJ_CLAUDE_SESSIONS="$r/sessions" CC_WJ_CLAUDE_PROJECTS="$r/projects" \
    PATH="$STUBS:$PATH" bash "$WJ" --repo "$r/primary" "$@" > "$T/$c.out" 2>&1
  echo "rc=$?" >> "$T/$c.out"
}
# <case> <tree>: the classification the run printed for wt-<tree>.
class_of() {
  awk -v want="/wts/wt-$2" '
    /^  WORKTREE  / { cur = $2 }
    /classification: / && substr(cur, length(cur) - length(want) + 1) == want { sub(/.*classification: /, ""); print; exit }
  ' "$T/$1.out"
}
claim_checks() { wc -l < "$CKSUM_CLAIMS" | tr -d ' '; }
claim_queries() { grep -c -- '-claim' "$CC_WJ_TRANSCRIPT_QUERY_TRACE" | tr -d ' '; }

# ─── (a) and (b): a report run ────────────────────────────────────────────────

fixture report
run report
cls="$(for k in a b c d e f g; do printf '%s=%s\n' "$k" "$(class_of report "$k")"; done)"
same "(a) report: wt-a is kept by the live session standing in it" "$(sed -n 's/^a=//p' <<<"$cls")" "KEEP(active-session)"
same "(a) report: wt-f is kept by the live session's tool call" "$(sed -n 's/^f=//p' <<<"$cls")" "KEEP(active-session)"
same "(a) report: wt-g is kept by the recent session's tool call" "$(sed -n 's/^g=//p' <<<"$cls")" "KEEP(recent-session)"
same "(a) report: b to e are removable" "$(sed -n 's/^[bcde]=//p' <<<"$cls" | sort -u)" "REMOVABLE"
if grep -q 'tool call in its current two user turns naming this worktree' "$T/report.out" &&
   grep -q 'scope=structured-tool-call' "$T/report.out"; then
  ok "(a) report: the live and recent keep reasons name the structured tool call"
else
  nok "(a) report: the live and recent keep reasons name the structured tool call"
fi
n_rep="$(claim_checks)"; q_rep="$(claim_queries)"
echo "# (b) report: $n_rep per-transcript checks, $q_rep transcript parses, for 12 transcripts and 6 trees asked"
same "(b) report: no transcript is left to the per-transcript check" "$n_rep" 0
same "(b) report: and parsed once" "$q_rep" 12

# ─── (a) and (b): an apply run ───────────────────────────────────────────────

fixture apply
run apply --apply
kept="$(for k in a b c d e f g; do [ -d "$T/apply/wts/wt-$k" ] && printf '%s' "$k"; done)"
same "(a) apply: a, f and g stay and b to e are removed" "$kept" "afg"
n_app="$(claim_checks)"; q_app="$(claim_queries)"
echo "# (b) apply: $n_app per-transcript checks, $q_app transcript parses (two session scans)"
same "(b) apply: no transcript is left to the per-transcript check" "$n_app" 0
same "(b) apply: and parsed once per session scan" "$q_app" 24

# ─── (c) what the one-pass answer leaves to the per-transcript check ─────────

U="$T/unit"; mkdir -p "$U/cache"
tgt="$U/the tree"; mkdir -p "$tgt"
other="$U/other"; mkdir -p "$other"
uni="$U/測試 transcript.jsonl"
{ user_line /; tool_line / "$tgt"; } > "$uni"
for k in plain changed fatal unsafe gone locked dup cursor; do { user_line /; tool_line / "$tgt"; } > "$U/$k.jsonl"; done
nomatch="$U/nomatch.jsonl"; { user_line /; tool_line / /elsewhere; } > "$nomatch"
cat > "$U/unit.sh" <<'UNIT'
source "$1"; U="$2"; tgt="$(_cc_wj_realpath "$3")"; other="$(_cc_wj_realpath "$4")"
for f in "$U"/*.jsonl; do _cc_wj_transcript_claims_path Claude "$f" "$tgt" >/dev/null 2>&1; done
shard() { printf 'claude-claim\t%s' "$1" | cksum | awk '{ print $1 "-" $2 }'; }
printf 'more\n' >> "$U/changed.jsonl"; touch -t 203001010000 "$U/changed.jsonl"
: > "$U/cache/$(shard "$U/fatal.jsonl").json.fatal"
: > "$U/cache/$(shard "$U/unsafe.jsonl").json.unsafe"
rm -f "$U/gone.jsonl"; chmod 000 "$U/locked.jsonl"
list=""
for f in "$U/測試 transcript.jsonl" "$U/nomatch.jsonl" "$U/plain.jsonl" "$U/changed.jsonl" "$U/fatal.jsonl" \
         "$U/unsafe.jsonl" "$U/gone.jsonl" "$U/locked.jsonl" "$U/dup.jsonl" "$U/dup.jsonl"; do
  list="$list${list:+$'\n'}Claude"$'\t'"sid"$'\t'"$f"
done
list="$list"$'\n'"Cursor"$'\t'"sid"$'\t'"$U/cursor.jsonl"
_cc_wj_claims_fast active "$list" "$tgt"; printf 'target=%s\n' "$_CC_WJ_CLAIMS_FAST"
_cc_wj_claims_fast active "$list" "$other"; printf 'other=%s\n' "$_CC_WJ_CLAIMS_FAST"
_cc_wj_claims_fast recent "Claude"$'\t'"sid"$'\t'"$U/plain.jsonl"$'\t'"123"$'\t'"transcript" "$tgt"
printf 'recent=%s\n' "$_CC_WJ_CLAIMS_FAST"
CC_WJ_TRANSCRIPT_CACHE_DIR="" _cc_wj_claims_fast active "$list" "$tgt"; printf 'nodir=[%s]\n' "$_CC_WJ_CLAIMS_FAST"
chmod 600 "$U/locked.jsonl"
UNIT
unit="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$U/cache" PATH="$STUBS:$PATH" bash "$U/unit.sh" "$WJ" "$U" "$tgt" "$other" 2>&1)"
# Positions: unicode name, no match, plain, changed, .fatal, .unsafe, gone, unreadable, dup, dup, unknown harness.
same "(c) a target named in the projection is 0, one not named is 1, and a unicode path keys the same shard" \
  "$(sed -n 's/^target=//p' <<<"$unit" | cut -c1-3)" "010"
locked_want="?"; [ "$(id -u)" -ne 0 ] || locked_want="0"   # root reads a mode-000 file
same "(c) changed, .fatal, .unsafe, gone, unreadable, named twice and unknown harness are left to the full check" \
  "$(sed -n 's/^target=//p' <<<"$unit" | cut -c4-)" "????${locked_want}???"
same "(c) another target reads the same projections" "$(sed -n 's/^other=//p' <<<"$unit" | cut -c1-3)" "111"
same "(c) the recent list's five fields are read the same way" "$(sed -n 's/^recent=//p' <<<"$unit")" "0"
same "(c) with no snapshot directory nothing is answered in one pass" "$(sed -n 's/^nodir=//p' <<<"$unit")" "[]"

# The /private alternate: a tool call that names the tree by the other spelling of its path (macOS temp dirs
# resolve under /private, a transcript may say it without). A wrong 1 here would let a claimed tree go.
A="$T/alt"; mkdir -p "$A/cache"
atgt="$A/tree"; mkdir -p "$atgt"
case "$(cd "$atgt" && pwd -P)" in
  /private/*) aspell="${atgt#/private}" ;;
  *) aspell="/private$atgt" ;;
esac
{ user_line /; tool_line / "$aspell"; } > "$A/alt.jsonl"
cat > "$A/unit.sh" <<'UNIT'
source "$1"; A="$2"; tgt="$(_cc_wj_realpath "$3")"
_cc_wj_transcript_claims_path Claude "$A/alt.jsonl" "$tgt" >/dev/null 2>&1
_cc_wj_claims_fast active "Claude"$'\t'"sid"$'\t'"$A/alt.jsonl" "$tgt"; printf 'alt=%s\n' "$_CC_WJ_CLAIMS_FAST"
UNIT
aunit="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$A/cache" PATH="$STUBS:$PATH" bash "$A/unit.sh" "$WJ" "$A" "$atgt" 2>&1)"
same "(c) a tool call naming the tree by its other /private spelling is 0" "$(sed -n 's/^alt=//p' <<<"$aunit")" "0"

# The whole-batch fallback: a helper that fails, or answers with the wrong length or a character other than
# 0, 1 or ?, leaves _CC_WJ_CLAIMS_FAST empty, so every transcript is asked the old way.
F="$T/fallback"; mkdir -p "$F/cache" "$F/py-wronglen" "$F/py-fails" "$F/py-badchar"
{ user_line /; tool_line / "$tgt"; } > "$F/t.jsonl"
printf '#!/bin/sh\nprintf "%%s\\n" 10\n' > "$F/py-wronglen/python3"
printf '#!/bin/sh\nexit 1\n' > "$F/py-fails/python3"
printf '#!/bin/sh\nprintf "%%s\\n" 0x1\n' > "$F/py-badchar/python3"
chmod +x "$F"/py-*/python3
cat > "$F/unit.sh" <<'UNIT'
source "$1"; F="$2"; tgt="$(_cc_wj_realpath "$3")"
list=""
for i in 1 2 3; do list="$list${list:+$'\n'}Claude"$'\t'"sid$i"$'\t'"$F/t.jsonl"; done
for v in wronglen fails badchar; do
  _CC_WJ_CLAIMS_FAST="stale"
  PATH="$F/py-$v:$PATH" _cc_wj_claims_fast active "$list" "$tgt"; printf '%s=[%s]\n' "$v" "$_CC_WJ_CLAIMS_FAST"
done
UNIT
funit="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$F/cache" PATH="$STUBS:$PATH" bash "$F/unit.sh" "$WJ" "$F" "$tgt" 2>&1)"
same "(c) an answer of the wrong length leaves every transcript to the full check" "$(sed -n 's/^wronglen=//p' <<<"$funit")" "[]"
same "(c) a helper that exits 1 leaves every transcript to the full check" "$(sed -n 's/^fails=//p' <<<"$funit")" "[]"
same "(c) an answer with a character other than 0, 1 or ? leaves every transcript to the full check" "$(sed -n 's/^badchar=//p' <<<"$funit")" "[]"

if [ "$failures" -eq 0 ]; then echo "# all passed"; exit 0; fi
echo "# $failures failed"; exit 1
