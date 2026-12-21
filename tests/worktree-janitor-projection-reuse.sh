#!/usr/bin/env bash
# worktree-janitor: a projection whose transcript has not changed is reused by the next session scan
# (stima-api#13464). Every session scan starts an empty projection cache generation, so the first tree to
# reach the structured question built a projection for every transcript (about 720) on every scan: 6 of 58
# sweeps from 2026-12-20T10:20Z spent 168-342 s in `claims`, one tree carrying 77-115 s of it. With
# CC_WJ_TRANSCRIPT_PROJECTION_DIR set, a projection built from a transcript's exact file identity is kept
# there and copied into the next scan's generation instead of being built again.
#   (a) Two scans over unchanged transcripts: the second builds no projection and answers the same.
#   (b) A transcript that grew, or whose mtime alone changed, or that was rewritten in place within the same
#       second at the same size, is built again and its new content is what the second scan answers.
#   (c) A .fatal or .unsafe projection is never kept, so the next scan answers ? and the full check fails
#       closed as before. A projection built from a generation offset snapshot that the transcript has
#       outgrown (one loaded with allow_growth) is never kept either.
#   (d) The projection of a transcript that was deleted is removed at the next scan; the directory is 0700.
#   (e) A reused projection is byte for byte the one a fresh build of the same transcript makes.
#   (g) A kept projection is reused only when it is whole: a truncated tail, a flipped byte in its search
#       text, the previous format, another transcript's projection under this one's name, or one older than
#       CC_WJ_TRANSCRIPT_PROJECTION_MAX_AGE_DAYS (7) is built again and answered as a fresh build answers;
#       a symlinked projection directory is refused without touching its target. A kept file is bound to the
#       code that built its search text: one built by another builder is built again. The age knob is read
#       in base 10, and a kept file dated in the future is aged out.
#   (f) Two janitor report runs: the second parses no transcript and classifies the trees the same; a claim
#       added between runs is seen by the next one.
#   (h) Scheduled sweeps keep projections by default under the state directory (0700); a set-empty
#       CC_WJ_TRANSCRIPT_PROJECTION_DIR, in the environment or the config, turns that off; a path in the
#       config is honoured and an explicit environment value wins over it; a manual run keeps nothing.
# TAP-style; set WJ_SCRIPT to test another copy of the janitor.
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
unset CODEX_THREAD_ID CLAUDE_CODE_SESSION_ID CC_WJ_TRANSCRIPT_QUERY_TRACE CC_WJ_TRANSCRIPT_PROJECTION_DIR

user_line() { printf '{"type":"user","cwd":"%s","message":{"role":"user","content":"go on"}}\n' "$1"; }
tool_line() {
  printf '{"type":"assistant","cwd":"%s","message":{"role":"assistant","content":[{"type":"tool_use","name":"Bash","input":{"command":"ls %s"}}]}}\n' "$1" "$2"
}
count() { if [ -f "$1" ]; then wc -l < "$1" | tr -d ' '; else echo 0; fi; }
mode_of() { stat -f '%Lp' "$1" 2>/dev/null || stat -c '%a' "$1" 2>/dev/null; }
shard() { printf '%s\t%s' "$1" "$2" | cksum | awk '{ print $1 "-" $2 }'; }
set_mtime_ns() { python3 -c 'import os, sys; os.utime(sys.argv[1], ns=(int(sys.argv[2]), int(sys.argv[2])))' "$1" "$2"; }

# ─── units: one process per session scan, each with its own generation root ──

U="$T/unit"; mkdir -p "$U/t" "$U/none/sessions" "$U/none/projects"
P="$U/store"; IDX="$U/index"
tgt="$U/tree-x"; other="$U/tree-y"; mkdir -p "$tgt" "$other"
{ user_line /; tool_line / "$tgt"; } > "$U/t/plain.jsonl"
{ user_line /; tool_line / /elsewhere; } > "$U/t/nomatch.jsonl"
{ user_line /; tool_line / /elsewhere; } > "$U/t/grows.jsonl"
{ user_line /; tool_line / /elsewhere; } > "$U/t/touched.jsonl"
{ user_line /; tool_line / "$other"; } > "$U/t/inplace.jsonl"
{ user_line /; tool_line / /elsewhere; } > "$U/t/gone.jsonl"
{ user_line /; tool_line / "$tgt" | sed 's/]}}$//'; } > "$U/t/fatal.jsonl"
{ user_line /; printf '{"type":"progress","note":"%s"\n' "$tgt"; } > "$U/t/unsafe.jsonl"
NAMES="plain nomatch grows touched inplace gone fatal unsafe"
base_s="$(($(date +%s) - 3600))"
set_mtime_ns "$U/t/inplace.jsonl" "${base_s}000000100"
set_mtime_ns "$U/t/touched.jsonl" "${base_s}000000000"

cat > "$U/scan.sh" <<'UNIT'
# <janitor> <unit dir> <target> <generation root> <names...>: one session scan, then the one pass.
source "$1"; U="$2"; tgt="$(_cc_wj_realpath "$3")"; root="$4"; shift 4
export CC_WJ_CLAUDE_SESSIONS="$U/none/sessions" CC_WJ_CLAUDE_PROJECTS="$U/none/projects"
_CC_WJ_TRANSCRIPT_CACHE_ROOT="$root"; _CC_WJ_TRANSCRIPT_CACHE_GENERATION=0
_cc_wj_scan_active_sessions 24 || { echo "scan=failed"; exit 1; }
printf 'gen=%s\n' "$CC_WJ_TRANSCRIPT_CACHE_DIR"
list=""
for k in "$@"; do list="$list${list:+$'\n'}Claude"$'\t'"sid"$'\t'"$U/t/$k.jsonl"; done
_cc_wj_claims_fast recent "$list" "$tgt"; printf 'fast=%s\n' "$_CC_WJ_CLAIMS_FAST"
# The builds of the one pass; the full checks below trace their own parses.
cp "$CC_WJ_TRANSCRIPT_QUERY_TRACE" "$CC_WJ_TRANSCRIPT_QUERY_TRACE.fast"
for k in fatal unsafe; do
  case " $* " in *" $k "*) _cc_wj_transcript_claims_path Claude "$U/t/$k.jsonl" "$tgt"; printf '%s=%s\n' "$k" "$?" ;; esac
done
UNIT
# <n> <names...>: scan n with the persistent store; the output is $U/scan-<n>.out, the trace $U/scan-<n>.trace.
scan() {
  local n="$1"; shift
  : > "$U/scan-$n.trace"
  CC_WJ_TRANSCRIPT_PROJECTION_DIR="${STORE:-$P}" CC_WJ_TRANSCRIPT_INDEX_DIR="$IDX" \
    CC_WJ_TRANSCRIPT_QUERY_TRACE="$U/scan-$n.trace" CC_WJ_TRANSCRIPT_PROJECTION_MAX_AGE_DAYS="${MAXAGE:-}" \
    bash "$U/scan.sh" "${SCAN_WJ:-$WJ}" "$U" "$tgt" "$U/run-$n" "$@" > "$U/scan-$n.out" 2>&1
}
field() { sed -n "s/^$2=//p" "$U/scan-$1.out"; }
built() { awk -F '\t' '{ n = split($2, p, "/"); sub(/\.jsonl$/, "", p[n]); printf "%s%s", (c++ ? " " : ""), p[n] } END { print "" }' "$U/scan-$1.trace.fast"; }

# shellcheck disable=SC2086
scan 1 $NAMES
# Positions: plain nomatch grows touched inplace gone fatal unsafe.
same "scan 1 answers from fresh projections: named 0, not named 1, .fatal and .unsafe ?" "$(field 1 fast)" "011111??"
same "scan 1 builds every projection" "$(built 1)" "$NAMES"

# ─── (a) unchanged transcripts are not built again ───────────────────────────

scan 2 plain nomatch
same "(a) a second scan over unchanged transcripts builds no projection" "$(count "$U/scan-2.trace.fast")" 0
same "(a) and answers as the first" "$(field 2 fast)" "01"

# ─── (b) a changed transcript is built again and its new content answers ─────

tool_line / "$tgt/src" >> "$U/t/grows.jsonl"
set_mtime_ns "$U/t/touched.jsonl" "$((base_s + 7))000000000"
python3 - "$U/t/inplace.jsonl" "$other" "$tgt" <<'PY'
import sys
path, old, new = sys.argv[1:]
data = open(path, "rb").read()
assert len(old) == len(new) and old.encode() in data
with open(path, "r+b") as handle:
    handle.write(data.replace(old.encode(), new.encode()))
PY
set_mtime_ns "$U/t/inplace.jsonl" "${base_s}000000200"
rm -f "$U/t/gone.jsonl"
# What a killed writer leaves: an old temporary file goes at the next scan, a fresh one may be a live write.
printf 'partial' > "$P/.projection-old"; set_mtime_ns "$P/.projection-old" "${base_s}000000000"
printf 'partial' > "$P/.projection-new"
# shellcheck disable=SC2086
scan 3 $NAMES
same "(b) only the grown, touched and rewritten transcripts, the deleted one never, and the never-kept .fatal and .unsafe are built" \
  "$(built 3)" "grows touched inplace fatal unsafe"
# Positions: plain nomatch grows touched inplace gone.
same "(b) answers after the change: grown names the tree, touched does not, rewritten in place names it, deleted ?" \
  "$(field 3 fast | cut -c1-6)" "01010?"

# ─── (c) what may not be kept ────────────────────────────────────────────────

same "(c) .fatal and .unsafe stay ? in a later scan" "$(field 3 fast | cut -c7-8)" "??"
same "(c) the malformed tool record naming the tree still fails closed in the full check" "$(field 3 fatal)" "2"
same "(c) the malformed record carrying the tree's path still fails closed in the full check" "$(field 3 unsafe)" "2"
kept_bad=""
for k in fatal unsafe; do
  [ -e "$P/$(shard claude-claim "$U/t/$k.jsonl").projection" ] && kept_bad="$kept_bad $k"
done
same "(c) no projection of a .fatal or .unsafe transcript is kept" "$kept_bad" ""
# A generation offset snapshot is loaded with allow_growth: ranges from an earlier size of a transcript
# that has grown since. A projection built from it describes the earlier transcript under the later
# identity and must not outlive its scan.
{ user_line /; tool_line / /elsewhere; } > "$U/t/stale.jsonl"
cat > "$U/stale.sh" <<'UNIT'
source "$1"; U="$2"; tgt="$(_cc_wj_realpath "$3")"
export CC_WJ_CLAUDE_SESSIONS="$U/none/sessions" CC_WJ_CLAUDE_PROJECTS="$U/none/projects"
_CC_WJ_TRANSCRIPT_CACHE_ROOT="$U/run-stale"; _CC_WJ_TRANSCRIPT_CACHE_GENERATION=0
_cc_wj_scan_active_sessions 24 || exit 1
_cc_wj_transcript_claims_path Claude "$U/t/stale.jsonl" "$tgt"
key="$(printf 'claude-claim\t%s' "$U/t/stale.jsonl" | cksum | awk '{ print $1 "-" $2 }')"
# A build that stopped after its offset snapshot: the projection files are gone, the snapshot stays.
rm -f "$CC_WJ_TRANSCRIPT_CACHE_DIR/$key.json.search" "$CC_WJ_TRANSCRIPT_CACHE_DIR/$key.json.identity"
printf '%s\n' "{\"type\":\"user\",\"cwd\":\"/\",\"message\":{\"role\":\"user\",\"content\":\"next\"}}" >> "$U/t/stale.jsonl"
printf '%s\n' "{\"type\":\"assistant\",\"cwd\":\"/\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"name\":\"Bash\",\"input\":{\"command\":\"ls $tgt\"}}]}}" >> "$U/t/stale.jsonl"
_cc_wj_claims_fast recent "Claude"$'\t'"sid"$'\t'"$U/t/stale.jsonl" "$tgt"; printf 'fast=%s\n' "$_CC_WJ_CLAIMS_FAST"
UNIT
CC_WJ_TRANSCRIPT_PROJECTION_DIR="$P" CC_WJ_TRANSCRIPT_INDEX_DIR="$IDX" \
  bash "$U/stale.sh" "$WJ" "$U" "$tgt" > "$U/stale.out" 2>&1
same "(c) within its scan the outgrown snapshot answers as before (the generation's own semantics)" \
  "$(sed -n 's/^fast=//p' "$U/stale.out")" "1"
if [ -e "$P/$(shard claude-claim "$U/t/stale.jsonl").projection" ]; then
  nok "(c) a projection built from an outgrown offset snapshot is not kept"
else
  ok "(c) a projection built from an outgrown offset snapshot is not kept"
fi
scan 4 stale
same "(c) so the next scan builds it again" "$(built 4)" "stale"
same "(c) and sees the claim the outgrown snapshot missed" "$(field 4 fast)" "0"

# A kept projection that cannot be read as one (its offset snapshot is not JSON) is neither answered
# from nor left in the way: the transcript is built as if nothing was kept. The file is rewritten whole in
# its own format (with a matching digest in format 2), so only the snapshot's JSON is wrong.
python3 - "$P/$(shard claude-claim "$U/t/plain.jsonl").projection" <<'PY'
import hashlib, sys
path = sys.argv[1]
blob = open(path, "rb").read()
if blob.startswith(b"cc-wj-projection 1\n"):
    rest = blob[len(b"cc-wj-projection 1\n"):]
    size, _, rest = rest.partition(b"\n")
    ident, rest = rest[:int(size)], rest[int(size):]
    size, _, rest = rest.partition(b"\n")
    search = rest[int(size):]
    blob = b"cc-wj-projection 1\n" + b"%d\n" % len(ident) + ident + b"1\n{" + search
else:
    magic = b"cc-wj-projection 2\n"
    lengths, _, rest = blob[len(magic):].partition(b"\n")
    _, _, payload = rest.partition(b"\n")
    li, ls, lq = (int(x) for x in lengths.split(b" "))
    ident, search = payload[:li], payload[li + ls:]
    payload = ident + b"{" + search
    blob = magic + b"%d 1 %d\n" % (li, lq) + hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload
open(path, "wb").write(blob)
PY
scan 5 plain
same "(c) a kept projection whose offset snapshot is corrupt is built again" "$(built 5)" "plain"
same "(c) and answered from that build" "$(field 5 fast)" "0"

# ─── (d) bounded and private ─────────────────────────────────────────────────

if [ -e "$P/$(shard claude-claim "$U/t/gone.jsonl").projection" ]; then
  nok "(d) the projection of a deleted transcript is removed at the next scan"
else
  ok "(d) the projection of a deleted transcript is removed at the next scan"
fi
same "(d) the projections of the transcripts that remain are kept" \
  "$(for k in plain nomatch grows touched inplace; do [ -e "$P/$(shard claude-claim "$U/t/$k.jsonl").projection" ] && printf '%s ' "$k"; done)" \
  "plain nomatch grows touched inplace "
same "(d) a killed writer's old temporary file is removed, a fresh one is left" \
  "$(cd "$P" && ls -A | grep '^\.projection-' | tr '\n' ' ')" ".projection-new "
same "(d) the projection directory is 0700" "$(mode_of "$P")" "700"
same "(d) each kept projection is 0600" \
  "$(for f in "$P"/*.projection; do mode_of "$f"; done | sort -u | tr '\n' ' ')" "600 "

# ─── (e) a reused projection is what a fresh build makes ─────────────────────

gen2="$(field 2 gen)"
FRESH="$U/fresh"; mkdir -p "$FRESH/cache"
cat > "$U/fresh.sh" <<'UNIT'
source "$1"; U="$2"; tgt="$(_cc_wj_realpath "$3")"
_cc_wj_claims_fast recent "Claude"$'\t'"sid"$'\t'"$U/t/plain.jsonl"$'\n'"Claude"$'\t'"sid"$'\t'"$U/t/nomatch.jsonl" "$tgt"
UNIT
CC_WJ_TRANSCRIPT_CACHE_DIR="$FRESH/cache" CC_WJ_TRANSCRIPT_INDEX_DIR="$FRESH/index" \
  bash "$U/fresh.sh" "$WJ" "$U" "$tgt" >/dev/null 2>&1
same "(e) the reused generation holds the same projection files as a fresh build" \
  "$(cd "$gen2" && find . -type f | sort | tr '\n' ' ')" "$(cd "$FRESH/cache" && find . -type f | sort | tr '\n' ' ')"
if [ -n "$(cd "$gen2" && find . -type f)" ] && diff -r "$gen2" "$FRESH/cache" >/dev/null; then
  ok "(e) byte for byte"
else
  nok "(e) byte for byte"
fi

# ─── (g) only a whole, current projection is reused ──────────────────────────

entry_of() { printf '%s/%s.projection' "${2:-$P}" "$(shard claude-claim "$U/t/$1.jsonl")"; }
# The kept file is whole: magic 2, three lengths that consume it exactly, and a sha256 digest.
valid() {
  python3 - "$1" <<'PY'
import hashlib, sys
blob = open(sys.argv[1], "rb").read()
magic = b"cc-wj-projection 2\n"
assert blob.startswith(magic)
lengths, _, rest = blob[len(magic):].partition(b"\n")
digest, _, payload = rest.partition(b"\n")
sizes = [int(x) for x in lengths.split(b" ")]
assert len(sizes) == 3 and sum(sizes) == len(payload)
assert len(digest) == 64 and all(c in b"0123456789abcdef" for c in digest)
print("valid")
PY
}
damage() { # <entry> <truncate|flip>
  python3 - "$1" "$2" <<'PY'
import sys
path, how = sys.argv[1:]
blob = open(path, "rb").read()
if how == "truncate":
    blob = blob[:-8]
else:
    at = blob.rindex(b"tree-x")
    blob = blob[:at] + b"tree-q" + blob[at + 6:]
open(path, "wb").write(blob)
PY
}
cp "$(entry_of plain)" "$U/plain.kept"   # each damage starts from the same whole file
damage "$(entry_of plain)" truncate
scan 6 plain
same "(g) a kept projection that lost its tail is built again" "$(built 6)" "plain"
same "(g) and answered as a fresh build answers (named)" "$(field 6 fast)" "0"
same "(g) and the kept file is rewritten whole" "$(valid "$(entry_of plain)" 2>/dev/null)" "valid"
cp "$U/plain.kept" "$(entry_of plain)"
damage "$(entry_of plain)" flip
scan 7 plain
same "(g) a kept projection with a flipped byte in its search text is built again" "$(built 7)" "plain"
same "(g) and answered as a fresh build answers (named)" "$(field 7 fast)" "0"
same "(g) and the kept file is rewritten whole" "$(valid "$(entry_of plain)" 2>/dev/null)" "valid"
# The previous format: lengths for identity and offset snapshot, search text to the end, no digest.
gen7="$(field 7 gen)"; k7="$gen7/$(shard claude-claim "$U/t/plain.jsonl").json"
python3 - "$k7" "$(entry_of plain)" <<'PY'
import sys
base, entry = sys.argv[1:]
ident, snap, search = (open(base + s, "rb").read() for s in (".identity", "", ".search"))
open(entry, "wb").write(b"cc-wj-projection 1\n" + b"%d\n" % len(ident) + ident + b"%d\n" % len(snap) + snap + search)
PY
printf 'not a projection' > "$P/1-1.projection"
scan 8 plain
same "(g) a kept projection of the previous format is not reused" "$(built 8)" "plain"
same "(g) and answered as a fresh build answers (named)" "$(field 8 fast)" "0"
same "(g) and replaced by a whole one" "$(valid "$(entry_of plain)" 2>/dev/null)" "valid"
if [ -e "$P/1-1.projection" ]; then nok "(g) a file of unknown format is removed"; else ok "(g) a file of unknown format is removed"; fi
# Another transcript's projection under this one's name: its identity names the other path.
cp "$(entry_of plain)" "$(entry_of nomatch)"
scan 9 nomatch
same "(g) another transcript's projection under this one's name is not reused" "$(built 9)" "nomatch"
same "(g) and the answer is this transcript's own (not named)" "$(field 9 fast)" "1"
# The age cap: by the kept file's mtime, the time it was built; a reuse does not rewrite it.
now_s="$(date +%s)"
set_mtime_ns "$(entry_of plain)" "$((now_s - 6 * 86400))000000000"
scan 10 plain
same "(g) a kept projection younger than 7 days is reused" "$(built 10)" ""
same "(g) and a reuse leaves its age as it was" \
  "$(python3 -c 'import os, sys; print(int(os.stat(sys.argv[1]).st_mtime) // 86400)' "$(entry_of plain)")" "$(((now_s - 6 * 86400) / 86400))"
set_mtime_ns "$(entry_of plain)" "$((now_s - 8 * 86400))000000000"
scan 11 plain
same "(g) one older than 7 days is removed and built again" "$(built 11)" "plain"
same "(g) and answered as a fresh build answers (named)" "$(field 11 fast)" "0"
set_mtime_ns "$(entry_of plain)" "$((now_s - 2 * 86400))000000000"
MAXAGE=1 scan 12 plain
same "(g) CC_WJ_TRANSCRIPT_PROJECTION_MAX_AGE_DAYS=1: a 2-day-old one is built again" "$(built 12)" "plain"
# A symlinked projection directory: refused, its target untouched, the transcript answered as before.
mkdir -p "$U/elsewhere-store"; chmod 755 "$U/elsewhere-store"; ln -s "$U/elsewhere-store" "$U/linked-store"
STORE="$U/linked-store" scan 13 plain
same "(g) a symlinked projection directory leaves its target's mode as it was" "$(mode_of "$U/elsewhere-store")" "755"
same "(g) and is not used" "$(ls -A "$U/elsewhere-store" | wc -l | tr -d ' ')" "0"
same "(g) and the transcript is answered as a fresh build answers" "$(built 13) $(field 13 fast)" "plain 0"
STORE="$U/linked-store/" scan 14 plain
same "(g) the same symlink given with a trailing slash leaves its target's mode as it was" "$(mode_of "$U/elsewhere-store")" "755"
same "(g) and is not used" "$(ls -A "$U/elsewhere-store" | wc -l | tr -d ' ')" "0"
# Another builder: a janitor whose projection leaves the tool inputs out of the search text, as an older
# one that did not know a field would. Its kept file is not reused by this janitor.
OLD_WJ="$U/old-builder.sh"
python3 - "$WJ" "$OLD_WJ" <<'PY'
import sys
src = open(sys.argv[1]).read()
line = 'texts.extend(searchable_texts(item.get("input", "")))'
assert src.count(line) == 1
open(sys.argv[2], "w").write(src.replace(line, "pass"))
PY
{ user_line /; tool_line / "$tgt"; } > "$U/t/builder.jsonl"
SCAN_WJ="$OLD_WJ" scan 15 builder
same "(g) the other builder answers from its own search text (not named)" "$(built 15) $(field 15 fast)" "builder 1"
cp "$(entry_of builder)" "$U/builder.kept"
scan 16 builder
same "(g) a kept file of another builder is not reused" "$(built 16)" "builder"
same "(g) and answered as a fresh build answers (named)" "$(field 16 fast)" "0"
if cmp -s "$(entry_of builder)" "$U/builder.kept"; then
  nok "(g) and rewritten by this builder"
else
  same "(g) and rewritten by this builder" "$(valid "$(entry_of builder)" 2>/dev/null)" "valid"
fi
scan 17 builder
same "(g) which the next scan reuses" "$(built 17) $(field 17 fast)" " 0"
# A kept file dated in the future is aged out, not kept forever.
set_mtime_ns "$(entry_of plain)" "$((now_s + 30 * 86400))000000000"
scan 18 plain
same "(g) a kept file dated 30 days ahead is removed and built again" "$(built 18) $(field 18 fast)" "plain 0"
# The age knob is read in base 10: 00 is not 0 seconds, 08 is not an octal error, 010 is ten days.
ages="$(for d in 00 08 010; do
  CC_WJ_TRANSCRIPT_PROJECTION_MAX_AGE_DAYS="$d" bash -c 'source "$1"; _cc_wj_projection_max_age_seconds' _ "$WJ" 2>/dev/null
  printf ' '
done)"
same "(g) CC_WJ_TRANSCRIPT_PROJECTION_MAX_AGE_DAYS 00, 08, 010 are 7, 8 and 10 days" "$ages" "604800 691200 864000 "

# ─── (f) two janitor runs ────────────────────────────────────────────────────

RECENT=6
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
  sid="11111111-2222-4333-8444-555555555555"
  pid="$(python3 -c 'import time; time.sleep(300)' "$sid" </dev/null >/dev/null 2>&1 & echo $!)"
  PIDS="$PIDS $pid"
  printf '{"pid":%s,"sessionId":"%s","cwd":"%s"}\n' "$pid" "$sid" "$r/primary" > "$r/sessions/$pid.json"
  { user_line "$r/primary"; tool_line "$r/primary" /usr; } > "$r/projects/p/$sid.jsonl"
  { user_line "$r/primary"; tool_line "$r/primary" "$r/wts/wt-a/src"; } > "$r/projects/p/30000000-2222-4333-8444-555555555555.jsonl"
  for i in $(seq 1 $((RECENT - 1))); do
    { user_line "$r/primary"; tool_line "$r/primary" "/elsewhere/$i"; } > "$r/projects/p/$(printf '4%07d' "$i")-2222-4333-8444-555555555555.jsonl"
  done
}
run() {
  local c="$1" r="$T/sweep"
  export CC_WJ_TRANSCRIPT_QUERY_TRACE="$T/$c.query"; : > "$CC_WJ_TRANSCRIPT_QUERY_TRACE"
  CC_WJ_LOG="$T/$c.log" CC_WJ_STATE_DIR="$T/sweep.state" CC_WJ_TRANSCRIPT_PROJECTION_DIR="$T/sweep.projections" \
    CC_WJ_CLAUDE_SESSIONS="$r/sessions" CC_WJ_CLAUDE_PROJECTS="$r/projects" \
    PATH="$STUBS:$PATH" bash "$WJ" --repo "$r/primary" > "$T/$c.out" 2>&1
  echo "rc=$?" >> "$T/$c.out"
  unset CC_WJ_TRANSCRIPT_QUERY_TRACE
}
classes() {
  awk '
    /^  WORKTREE  / { cur = $2; sub(/.*\/wts\//, "", cur) }
    /classification: / { c = $0; sub(/.*classification: /, "", c); printf "%s=%s ", cur, c }
  ' "$T/$1.out"
}
parses() { grep -c -- '-claim' "$1" | tr -d ' '; }

fixture sweep
run first
run second
same "(f) the first run keeps wt-a by its tool call and finds wt-b, wt-c removable" \
  "$(classes first)" "wt-a=KEEP(recent-session) wt-b=REMOVABLE wt-c=REMOVABLE "
same "(f) the first run parses every transcript" "$(parses "$T/first.query")" $((RECENT + 1))
same "(f) the second run over unchanged transcripts parses none" "$(parses "$T/second.query")" 0
same "(f) and classifies the trees the same" "$(classes second)" "$(classes first)"
tool_line "$T/sweep/primary" "$T/sweep/wts/wt-b" >> "$T/sweep/projects/p/40000001-2222-4333-8444-555555555555.jsonl"
run third
same "(f) a claim added between runs is seen by the next run" \
  "$(classes third)" "wt-a=KEEP(recent-session) wt-b=KEEP(recent-session) wt-c=REMOVABLE "
same "(f) which parses only the changed transcript" "$(parses "$T/third.query")" 1

# ─── (h) the default: scheduled sweeps keep projections under the state directory ─

# <case> [env arguments]: one scheduled report-only sweep of the (f) fixture.
run_sched() {
  local c="$1"; shift
  env "$@" CC_WJ_LOG="$T/$c.log" CC_WJ_CLAUDE_SESSIONS="$T/sweep/sessions" CC_WJ_CLAUDE_PROJECTS="$T/sweep/projects" \
    PATH="$STUBS:$PATH" bash "$WJ" --scheduled --repo "$T/sweep/primary" > "$T/$c.out" 2>&1
  echo "rc=$?" >> "$T/$c.out"
}
kept_in() { if [ -d "$1" ]; then find "$1" -name '*.projection' | wc -l | tr -d ' '; else echo none; fi; }
swept() { grep -c 'classification: ' "$T/$1.out" | tr -d ' '; }
SWEPT=$((RECENT + 1))

run_sched hdef -u CC_WJ_TRANSCRIPT_PROJECTION_DIR CC_WJ_STATE_DIR="$T/hdef.state"
same "(h) unset: the scheduled sweep classifies the trees" "$(swept hdef)" 3
same "(h) unset: it keeps a projection of every transcript under <state>/transcript-projection" \
  "$(kept_in "$T/hdef.state/transcript-projection")" "$SWEPT"
same "(h) unset: that directory is 0700" "$(mode_of "$T/hdef.state/transcript-projection" 2>/dev/null)" "700"

run_sched hempty CC_WJ_TRANSCRIPT_PROJECTION_DIR= CC_WJ_STATE_DIR="$T/hempty.state"
same "(h) set empty: the scheduled sweep classifies the trees" "$(swept hempty)" 3
same "(h) set empty: no projection directory is made" "$(kept_in "$T/hempty.state/transcript-projection")" none

printf 'CC_WJ_TRANSCRIPT_PROJECTION_DIR="%s"\n' "$T/hconf.store" > "$T/hconf.conf"
run_sched hconf -u CC_WJ_TRANSCRIPT_PROJECTION_DIR CC_WJ_CONFIG="$T/hconf.conf" CC_WJ_STATE_DIR="$T/hconf.state"
same "(h) a path in the config is where projections are kept" "$(kept_in "$T/hconf.store")" "$SWEPT"
same "(h) and not under the state directory" "$(kept_in "$T/hconf.state/transcript-projection")" none

printf 'CC_WJ_TRANSCRIPT_PROJECTION_DIR=\n' > "$T/hconfe.conf"
run_sched hconfe -u CC_WJ_TRANSCRIPT_PROJECTION_DIR CC_WJ_CONFIG="$T/hconfe.conf" CC_WJ_STATE_DIR="$T/hconfe.state"
same "(h) a set-empty line in the config turns it off" "$(swept hconfe) $(kept_in "$T/hconfe.state/transcript-projection")" "3 none"

printf 'CC_WJ_TRANSCRIPT_PROJECTION_DIR="%s"\n' "$T/henv-conf.store" > "$T/henv.conf"
run_sched henv CC_WJ_TRANSCRIPT_PROJECTION_DIR="$T/henv.store" CC_WJ_CONFIG="$T/henv.conf" CC_WJ_STATE_DIR="$T/henv.state"
same "(h) an explicit environment value wins over the config" "$(kept_in "$T/henv.store")" "$SWEPT"
same "(h) so the config's path is not used by that run" "$(kept_in "$T/henv-conf.store")" none

env -u CC_WJ_TRANSCRIPT_PROJECTION_DIR CC_WJ_STATE_DIR="$T/hman.state" CC_WJ_LOG="$T/hman.log" \
  CC_WJ_CLAUDE_SESSIONS="$T/sweep/sessions" CC_WJ_CLAUDE_PROJECTS="$T/sweep/projects" \
  PATH="$STUBS:$PATH" bash "$WJ" --repo "$T/sweep/primary" > "$T/hman.out" 2>&1
same "(h) a manual run classifies the trees and keeps no projection by default" \
  "$(swept hman) $(kept_in "$T/hman.state/transcript-projection")" "3 none"

if [ "$failures" -eq 0 ]; then echo "# all passed"; exit 0; fi
echo "# $failures failed"; exit 1
