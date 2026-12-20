#!/usr/bin/env bash
# worktree-janitor (stima-api#13464): an error the per-transcript check did not expect is doubt.
#
# The check answers 0 (the transcript names the tree), 1 (it does not) or 2 (it cannot say), and
# a tree may be removed on 1. The program caught OSError only, so any other error left with
# Python's own status for an uncaught exception, which is also 1. A record nested deeper than
# json can load raises RecursionError: a transcript whose current turn named the tree (a tool
# call on it), followed by one such record, was answered "does not name it".
#      D1  that transcript, asked as Claude and as Codex                 -> 2, not 1
#      D2  the same transcript without the deep record                   -> 0 (the claim is still read)
#      D3  a transcript that names nothing                               -> 1 (the answer is not lost)
#      D4  the structured question (_cc_wj_transcript_claims_path)       -> 2 for D1
#      D5  a python3 that is killed before it answers (status 137)       -> 2, not 137
#
# No git repository is needed: the check reads one file. TAP-style; set WJ_SCRIPT to test
# another copy of the janitor.
set -uo pipefail
export CC_WJ_INSTABOX_RUNNER=/nonexistent/instabox_task_runner.py

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WJ="${WJ_SCRIPT:-$ROOT_DIR/shell/worktree-janitor.sh}"
failures=0
ok() { printf 'ok - %s\n' "$1"; }
nok() { printf 'not ok - %s\n' "$1"; failures=$((failures + 1)); }
eq() { local name=$1 got=$2 want=$3; if [ "$got" = "$want" ]; then ok "$name"; else nok "$name (got '$got', want '$want')"; fi; }

T="$(cd "$(mktemp -d)" && pwd -P)"
cleanup() { rm -rf "$T"; }
trap cleanup EXIT
mkdir -p "$T/wt" "$T/projects/x"
SID=11111111-2222-3333-4444-555555555555

python3 - "$T" "$SID" <<'PY'
import json, sys
t, sid = sys.argv[1], sys.argv[2]
turn = json.dumps({"type": "user", "cwd": "/elsewhere", "message": {"role": "user", "content": "go on"}})
named = turn + "\n" + json.dumps({"type": "assistant", "cwd": "/elsewhere", "message": {"role": "assistant", "content": [
    {"type": "tool_use", "name": "Bash", "input": {"command": "ls " + t + "/wt"}}]}})
plain = json.dumps({"type": "user", "cwd": "/elsewhere", "message": {"role": "user", "content": "nothing to see"}})
deep = '{"type":"user","role":"user","x":' + "[" * 200000 + "]" * 200000 + "}"
with open(f"{t}/projects/x/{sid}.jsonl", "w") as f:
    f.write(named + "\n" + deep + "\n")
with open(t + "/named.jsonl", "w") as f:
    f.write(named + "\n")
with open(t + "/plain.jsonl", "w") as f:
    f.write(plain + "\n")
PY

ask() { # <mode> <file> [cache tag]
  local tag="${3:-$1}"
  mkdir -p "$T/cache-$tag" "$T/index-$tag"
  TREE="$T/wt" F="$2" MODE="$1" CC_WJ_TRANSCRIPT_CACHE_DIR="$T/cache-$tag" CC_WJ_TRANSCRIPT_INDEX_DIR="$T/index-$tag" \
    CC_WJ_TRANSCRIPT_RETRY_SECONDS=0 bash -c 'set +u; . "$1"; _cc_wj_transcript_tail_query "$MODE" "$F" "$TREE" "$TREE" >/dev/null 2>&1; echo "$?"' _ "$WJ"
}

eq "D1 a Claude transcript with a record json cannot load is doubt" "$(ask claude-claim "$T/projects/x/$SID.jsonl" d1c)" 2
eq "D1 a Codex transcript with a record json cannot load is doubt" "$(ask codex-claim "$T/projects/x/$SID.jsonl" d1x)" 2
eq "D2 without that record the claim is read" "$(ask claude-claim "$T/named.jsonl" d2)" 0
eq "D3 a transcript that names nothing still answers 1" "$(ask claude-claim "$T/plain.jsonl" d3)" 1

mkdir -p "$T/cache-d4" "$T/index-d4"
got="$(TREE="$T/wt" F="$T/projects/x/$SID.jsonl" CC_WJ_TRANSCRIPT_CACHE_DIR="$T/cache-d4" CC_WJ_TRANSCRIPT_INDEX_DIR="$T/index-d4" \
  CC_WJ_TRANSCRIPT_RETRY_SECONDS=0 bash -c 'set +u; . "$1"; _cc_wj_transcript_claims_path Claude "$F" "$TREE" >/dev/null 2>&1; echo "$?"' _ "$WJ")"
eq "D4 the structured question answers doubt too" "$got" 2

mkdir -p "$T/killed"
printf '#!/bin/sh\nkill -9 $$\n' > "$T/killed/python3"
chmod 755 "$T/killed/python3"
eq "D5 a python3 killed before it answers is doubt" "$(PATH="$T/killed:$PATH" ask claude-claim "$T/plain.jsonl" d5)" 2
mkdir -p "$T/cache-d5s" "$T/index-d5s"
got="$(PATH="$T/killed:$PATH" TREE="$T/wt" F="$T/plain.jsonl" CC_WJ_TRANSCRIPT_CACHE_DIR="$T/cache-d5s" CC_WJ_TRANSCRIPT_INDEX_DIR="$T/index-d5s" \
  CC_WJ_TRANSCRIPT_RETRY_SECONDS=0 bash -c 'set +u; . "$1"; _cc_wj_transcript_claims_path Claude "$F" "$TREE" >/dev/null 2>&1; echo "$?"' _ "$WJ")"
eq "D5 the structured question answers doubt for it too" "$got" 2

if [ "$failures" -eq 0 ]; then echo "# all passed"; else echo "# $failures failed"; exit 1; fi
