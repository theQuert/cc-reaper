#!/usr/bin/env bash
# worktree-janitor: the first tree of a session scan asks its transcripts in one process too (stima-api#13464).
#   Every session scan starts an empty projection cache, and #223's one pass answered ? for a transcript with
#   no projection yet, so the first tree to reach the structured question asked every transcript the slow way:
#   on 2026-12-20 the full sweeps spent 65-80 s of `claims` on that one tree (710 recent and 12 live
#   transcripts, all ?). The one pass now builds a missing projection with the per-transcript check's own
#   program and answers from it.
#   (a) Three clean, landed, idle trees asked in path order; wt-a, the first, is named by a tool call of one
#       of 24 recent sessions, and a live session names none. wt-a is kept by that tool call and b, c are
#       removable, in a report run and in an apply run; no transcript is left to the per-transcript check
#       (it was 25, every transcript, for wt-a) and each is still parsed once per session scan.
#   (b) What a build cannot settle stays ? and keeps its slow answer: a malformed tool record naming the tree
#       (.fatal, still 2), a malformed record carrying a path (.unsafe), an empty or missing transcript, one
#       named twice, an unknown harness. A program that does not compile builds nothing.
#   (c) The projections and offset index it builds are byte for byte the ones the per-transcript check builds.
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
export CC_WJ_TRANSCRIPT_RETRY_SECONDS=0
unset CC_WJ_NEW_RULES_MODE CC_WJ_SWEEP_BUDGET_SECONDS CC_WJ_SLOW_TREE_SECS CC_DJ_STATE_DIR CC_DJ_GROWTH_TARGETS
unset CC_WJ_LSOF_TIMEOUT_SECONDS CC_WJ_INBOUND_RESCAN_SECS CC_WJ_TRANSCRIPT_INDEX_DIR CC_WJ_TRANSCRIPT_CACHE_DIR
unset CODEX_THREAD_ID CLAUDE_CODE_SESSION_ID CC_WJ_TRANSCRIPT_QUERY_TRACE

# One Claude transcript line: a user turn, or an assistant turn whose one tool call runs `ls <path>`.
user_line() { printf '{"type":"user","cwd":"%s","message":{"role":"user","content":"go on"}}\n' "$1"; }
tool_line() {
  printf '{"type":"assistant","cwd":"%s","message":{"role":"assistant","content":[{"type":"tool_use","name":"Bash","input":{"command":"ls %s"}}]}}\n' "$1" "$2"
}

RECENT=24
# <case>: a repository with three landed worktrees wt-a..wt-c, one live Claude session, 24 recent ones.
fixture() {
  local r="$T/$1" k sid pid i
  mkdir -p "$r/wts" "$r/sessions" "$r/projects/p"
  G init -q --bare "$r/origin.git" -b main
  G clone -q "$r/origin.git" "$r/primary" 2>/dev/null
  echo init > "$r/primary/README.md"
  G -C "$r/primary" add README.md
  G -C "$r/primary" commit -qm init
  G -C "$r/primary" push -q origin main
  for k in a b c; do G -C "$r/primary" worktree add -q -b "$k" "$r/wts/wt-$k" main; done
  # Live, in the primary checkout, naming no tree. Started from a subshell so the kill at exit is not reported.
  sid="11111111-2222-4333-8444-555555555555"
  pid="$(python3 -c 'import time; time.sleep(300)' "$sid" </dev/null >/dev/null 2>&1 & echo $!)"
  PIDS="$PIDS $pid"
  printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$pid" "$sid" "$r/primary" > "$r/sessions/$pid.json"
  { user_line "$r/primary"; tool_line "$r/primary" /usr; } > "$r/projects/p/$sid.jsonl"
  # Recent, not live: the first names wt-a, the first tree asked; the rest a path outside every tree.
  { user_line "$r/primary"; tool_line "$r/primary" "$r/wts/wt-a/src"; } > "$r/projects/p/30000000-2222-4333-8444-555555555555.jsonl"
  for i in $(seq 1 $((RECENT - 1))); do
    { user_line "$r/primary"; tool_line "$r/primary" "/elsewhere/$i"; } > "$r/projects/p/$(printf '4%07d' "$i")-2222-4333-8444-555555555555.jsonl"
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
  unset CKSUM_CLAIMS CC_WJ_TRANSCRIPT_QUERY_TRACE
}
class_of() {
  awk -v want="/wts/wt-$2" '
    /^  WORKTREE  / { cur = $2 }
    /classification: / && substr(cur, length(cur) - length(want) + 1) == want { sub(/.*classification: /, ""); print; exit }
  ' "$T/$1.out"
}
count() { wc -l < "$1" | tr -d ' '; }
parses() { grep -c -- '-claim' "$1" | tr -d ' '; }

# ─── (a) a sweep ──────────────────────────────────────────────────────────────

fixture report
run report
same "(a) report: wt-a, the first tree asked, is kept by the recent session's tool call" "$(class_of report a)" "KEEP(recent-session)"
same "(a) report: wt-b is removable" "$(class_of report b)" "REMOVABLE"
same "(a) report: wt-c is removable" "$(class_of report c)" "REMOVABLE"
if grep -q 'scope=structured-tool-call' "$T/report.out"; then
  ok "(a) report: the keep reason names the structured tool call"
else
  nok "(a) report: the keep reason names the structured tool call"
fi
n_rep="$(count "$T/report.cksum")"; q_rep="$(parses "$T/report.query")"
echo "# (a) report: $n_rep per-transcript checks, $q_rep transcript parses, for $((RECENT + 1)) transcripts"
same "(a) report: no transcript is left to the per-transcript check" "$n_rep" 0
same "(a) report: each transcript is parsed once" "$q_rep" $((RECENT + 1))

fixture apply
run apply --apply
kept="$(for k in a b c; do [ -d "$T/apply/wts/wt-$k" ] && printf '%s' "$k"; done)"
same "(a) apply: wt-a stays and wt-b, wt-c are removed" "$kept" "a"
n_app="$(count "$T/apply.cksum")"; q_app="$(parses "$T/apply.query")"
echo "# (a) apply: $n_app per-transcript checks, $q_app transcript parses (two session scans)"
same "(a) apply: no transcript is left to the per-transcript check" "$n_app" 0
same "(a) apply: each transcript is parsed once per session scan" "$q_app" $((2 * (RECENT + 1)))

# ─── (b) what a build cannot settle ──────────────────────────────────────────

U="$T/unit"; mkdir -p "$U/cache" "$U/bad-cache" "$U/t"
tgt="$U/the tree"; mkdir -p "$tgt"
{ user_line /; tool_line / "$tgt"; } > "$U/t/plain.jsonl"
{ user_line /; tool_line / /elsewhere; } > "$U/t/nomatch.jsonl"
# A tool record cut short, naming the tree: .fatal. A record that is not JSON and carries a path: .unsafe.
{ user_line /; tool_line / "$tgt" | sed 's/]}}$//'; } > "$U/t/fatal.jsonl"
{ user_line /; printf '{"type":"progress","note":"%s"\n' "$tgt"; } > "$U/t/unsafe.jsonl"
: > "$U/t/empty.jsonl"
{ user_line /; tool_line / "$tgt"; } > "$U/t/dup.jsonl"
{ user_line /; tool_line / "$tgt"; } > "$U/t/cursor.jsonl"
cat > "$U/unit.sh" <<'UNIT'
source "$1"; U="$2"; tgt="$(_cc_wj_realpath "$3")"
list=""
for k in plain nomatch fatal unsafe empty gone dup dup; do
  list="$list${list:+$'\n'}Claude"$'\t'"sid"$'\t'"$U/t/$k.jsonl"
done
list="$list"$'\n'"Cursor"$'\t'"sid"$'\t'"$U/t/cursor.jsonl"
_cc_wj_claims_fast active "$list" "$tgt"; printf 'fast=%s\n' "$_CC_WJ_CLAIMS_FAST"
for k in fatal unsafe empty; do _cc_wj_transcript_claims_path Claude "$U/t/$k.jsonl" "$tgt"; printf '%s=%s\n' "$k" "$?"; done
shard() { printf 'claude-claim\t%s' "$1" | cksum | awk '{ print $1 "-" $2 }'; }
printf 'marks=%s%s\n' "$([ -e "$U/cache/$(shard "$U/t/fatal.jsonl").json.fatal" ] && echo F)" \
  "$([ -e "$U/cache/$(shard "$U/t/unsafe.jsonl").json.unsafe" ] && echo U)"
_CC_WJ_TAIL_QUERY_PY="this is not python ("
CC_WJ_TRANSCRIPT_CACHE_DIR="$U/bad-cache" _cc_wj_claims_fast active "$list" "$tgt"; printf 'nocompile=%s\n' "$_CC_WJ_CLAIMS_FAST"
printf 'nocompile_files=%s\n' "$(ls -A "$U/bad-cache" | wc -l | tr -d ' ')"
UNIT
unit="$(CC_WJ_TRANSCRIPT_CACHE_DIR="$U/cache" bash "$U/unit.sh" "$WJ" "$U" "$tgt" 2>&1)"
# Positions: plain, no match, .fatal, .unsafe, empty, gone, dup, dup, unknown harness.
same "(b) a transcript with no projection yet is answered in the one pass: named 0, not named 1" \
  "$(sed -n 's/^fast=//p' <<<"$unit" | cut -c1-2)" "01"
same "(b) .fatal, .unsafe, empty, gone, named twice and unknown harness stay ? for the full check" \
  "$(sed -n 's/^fast=//p' <<<"$unit" | cut -c3-)" "???????"
same "(b) the build marked the malformed records .fatal and .unsafe" "$(sed -n 's/^marks=//p' <<<"$unit")" "FU"
same "(b) the malformed tool record naming the tree still fails closed in the full check" "$(sed -n 's/^fatal=//p' <<<"$unit")" "2"
same "(b) the malformed record carrying the tree's path still fails closed in the full check" "$(sed -n 's/^unsafe=//p' <<<"$unit")" "2"
same "(b) the empty transcript is answered by the full check as before" "$(sed -n 's/^empty=//p' <<<"$unit")" "1"
same "(b) a program that does not compile answers nothing in the one pass" "$(sed -n 's/^nocompile=//p' <<<"$unit")" "?????????"
same "(b) and builds nothing" "$(sed -n 's/^nocompile_files=//p' <<<"$unit")" "0"

# ─── (c) the same projection files as the per-transcript check ───────────────

E="$T/equal"; mkdir -p "$E/fast" "$E/slow" "$E/t"
etgt="$E/tree"; mkdir -p "$etgt"
{ user_line /; tool_line / "$etgt"; } > "$E/t/one.jsonl"
{ user_line /; tool_line / /elsewhere; user_line /; tool_line / "$etgt/x"; } > "$E/t/two.jsonl"
{ user_line /; tool_line / "$etgt" | sed 's/]}}$//'; } > "$E/t/three.jsonl"
cat > "$E/unit.sh" <<'UNIT'
source "$1"; E="$2"; tgt="$(_cc_wj_realpath "$3")"
list=""
for k in one two three; do list="$list${list:+$'\n'}Claude"$'\t'"sid"$'\t'"$E/t/$k.jsonl"; done
CC_WJ_TRANSCRIPT_CACHE_DIR="$E/fast/cache" CC_WJ_TRANSCRIPT_INDEX_DIR="$E/fast/index" \
  _cc_wj_claims_fast recent "$list" "$tgt"
for k in one two three; do
  CC_WJ_TRANSCRIPT_CACHE_DIR="$E/slow/cache" CC_WJ_TRANSCRIPT_INDEX_DIR="$E/slow/index" \
    _cc_wj_transcript_claims_path Claude "$E/t/$k.jsonl" "$tgt"
done
UNIT
mkdir -p "$E/fast/cache" "$E/slow/cache"
bash "$E/unit.sh" "$WJ" "$E" "$etgt" >/dev/null 2>&1
same "(c) the one pass builds the same projection and index files" \
  "$(cd "$E/fast" && find . -type f | sort | tr '\n' ' ')" "$(cd "$E/slow" && find . -type f | sort | tr '\n' ' ')"
if [ -n "$(cd "$E/fast" && find . -type f)" ] && diff -r "$E/fast" "$E/slow" >/dev/null; then
  ok "(c) byte for byte"
else
  nok "(c) byte for byte"
fi
same "(c) the offset index directory is made 0700 as the per-transcript check makes it" \
  "$(stat -f '%Lp' "$E/fast/index" 2>/dev/null || stat -c '%a' "$E/fast/index" 2>/dev/null)" "700"

if [ "$failures" -eq 0 ]; then echo "# all passed"; exit 0; fi
echo "# $failures failed"; exit 1
