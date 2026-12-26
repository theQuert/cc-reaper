#!/usr/bin/env bash
# The LaunchAgent monitor's scan starts no process for a process it will not signal.
#
# stima-api#14336, measured on the Mac mini 2026-12-22: 592 processes, 350 orphan group
# leaders, and the scan started about 28 processes per process line and 3 per leader
# (17,000 a run, every 10 minutes; 744 process starts a second system-wide while it ran).
# The scan now skips, with shell builtins only, every line no selector pattern can match.
#
# Three things are held here:
#   1. the pids signalled over a table that walks every branch are the ones origin/main
#      signalled (the list below was produced by the script at 1501e23 on this table), and one
#      row is taken by the group scan alone, so a group scan that skips too much is seen;
#   2. the number of awk, grep and ps runs does not grow with the number of processes;
#   3. every alternative of every selector pattern must match one of the skip's words (a
#      word inside a group, a class or before `?`, `*`, `{` does not count), and a selector
#      of a shape this file cannot read fails: a pattern added later without its word
#      fails here and not on a host.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
MON="${MON_SCRIPT:-$ROOT_DIR/launchd/cc-reaper-monitor.sh}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/cc-monitor-scan.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT

failures=0
ok()  { printf "ok - %s\n" "$1"; }
bad() { printf "not ok - %s\n" "$1"; failures=$((failures + 1)); }

# One process per line: pid ppid tty cpu mem etime command...
# Run the monitor body once against the table in $1. Prints the pids it signalled; the
# awk, grep and ps runs it made are counted, one line each, in $tmp/runs.
run_monitor() {
  local table="$1"
  : > "$tmp/runs"
  (
    set +euo pipefail
    export HOME="$tmp/home" CC_REAPER_RULES_FILE="$tmp/no-rules.tsv" CC_NEVER_KILL_PIDS=""
    mkdir -p "$HOME"
    ps() {
      printf 'ps\n' >> "$tmp/runs"
      case "$*" in
        "-eo pid,ppid,pgid") command awk 'BEGIN { print "PID PPID PGID" } { print $1, $2, $1 }' "$table" ;;
        "-eo pid=,ppid=,tty=,%cpu=,%mem=,etime=,command=") command cat "$table" ;;
        "-eo pid,pgid") command awk '{ print $1, $1 }' "$table" ;;
        "-o command= -p "*) command awk -v p="${!#}" '$1 == p { $1=$2=$3=$4=$5=$6=""; sub(/^ +/, ""); print }' "$table" ;;
        "-o pgid= -p "*) command awk -v p="${!#}" '$1 == p { print $1 }' "$table" ;;
        "-eo pid,pgid,%cpu,%mem,command") command awk '{ print $1, $1, $4, $5, $7 }' "$table" ;;
        "-axo pid=,ppid=") command awk '{ print $1, $2 }' "$table" ;;
        *) printf '%s\n' "$*" >> "$tmp/unstubbed"; return 0 ;;
      esac
    }
    awk()  { printf 'awk\n'  >> "$tmp/runs"; command awk "$@"; }
    grep() { printf 'grep\n' >> "$tmp/runs"; command grep "$@"; }
    kill() {
      local a
      for a in "$@"; do case "$a" in -*) ;; *) printf '%s\n' "$a" >> "$tmp/signalled" ;; esac; done
      return 0
    }
    sleep() { :; }
    # shellcheck disable=SC1090
    source "$MON"
  ) >/dev/null 2>&1
  sort -un "$tmp/signalled" 2>/dev/null | tr '\n' ' '
  rm -f "$tmp/signalled"
}
runs() { wc -l < "$tmp/runs" | tr -d ' '; }

# ── 1. the same pids as before ───────────────────────────────────────────────
T="$tmp/table"
cat > "$T" <<'EOF'
960001 1 ?? 0.0 0.1 02:00:00 claude --output-format stream-json --verbose
960002 4242 ttys001 0.0 0.1 02:00:00 claude --output-format stream-json --verbose
960003 1 ?? 0.0 0.1 00:05 node /opt/x/mcp-server-foo/index.js
960004 4242 ?? 0.0 0.1 09:00:00 node /opt/x/mcp-server-foo/index.js
960005 1 ?? 0.0 0.1 00:10 npx -y some-mcp-server
960006 1 ?? 0.0 0.1 00:10 npm exec @cloudflare/mcp-server-cloudflare@latest
960007 1 ?? 0.0 0.1 00:10 node /x/worker-service.cjs --daemon
960008 1 ?? 0.0 0.1 00:10 bun run worker-service
960009 1 ?? 0.0 0.1 00:10 node /x/claude/cli.js --subagent
960010 4242 ?? 0.0 0.1 00:10 node /x/claude/cli.js --subagent
960011 1 ?? 0.0 0.1 00:01 /x/agent-browser-darwin-arm64 --port 9
960012 4242 ttys002 0.0 0.1 07:00:00 /x/agent-browser-darwin-arm64 --port 9
960013 4242 ttys002 0.0 0.1 05:59:59 /x/agent-browser-darwin-arm64 --port 9
960014 4242 ?? 0.0 0.1 08:09:10 /Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing --user-data-dir=/tmp/agent-browser-chrome-abc
960015 4242 ?? 0.0 0.1 1-00:00:00 /x/chrome --user-data-dir=/tmp/agent-browser-chrome-def
960016 4242 ?? 0.0 0.1 09:08:07 /x/chrome --user-data-dir=/tmp/puppeteer_dev_chrome_profile-ghi
960017 4242 ?? 0.0 0.1 10:00 /x/chrome --user-data-dir=/tmp/puppeteer_dev_chrome_profile-jkl
960018 1 ?? 0.0 0.1 00:10 /x/chrome --user-data-dir=/tmp/puppeteer_dev_chrome_profile-mno
960019 1 ?? 0.0 0.1 00:10 node /usr/local/bin/codex --yolo
960020 4242 ?? 0.0 0.1 08:00:00 node /usr/local/bin/codex resume
960021 4242 ttys003 0.0 0.1 08:00:00 node /usr/local/bin/codex
960022 4242 ?? 0.0 0.1 00:30 node /usr/local/bin/codex
960023 1 ?? 0.0 0.1 08:00:00 node /usr/local/bin/codex app-server --listen
960024 1 ?? 0.0 0.1 08:00:00 /x/app-server-broker --for codex
960025 1 ?? 0.0 0.1 00:10 /x/node_modules/@openai/codex/vendor/codex/codex --yolo
960026 4242 ?? 0.0 0.1 06:00:00 /x/vendor/codex/codex resume abc
960027 1 ?? 0.0 0.1 00:10 npm exec mcp-remote https://example.invalid/sse
960028 4242 ?? 0.0 0.1 06:00:01 npm exec mcp-foo
960029 4242 ttys004 0.0 0.1 09:00:00 npm exec mcp-foo
960030 1 ?? 0.0 0.1 03:00:00 npx chrome-devtools-mcp@latest --autoConnect
960031 1 ?? 0.0 0.1 03:00:00 npm exec @upstash/context7-mcp
960032 1 ?? 0.0 0.1 03:00:00 npm exec @supabase/mcp-server-supabase
960033 1 ?? 0.0 0.1 03:00:00 node /x/claude-mem/worker-service.cjs
960034 1 ?? 0.0 0.1 03:00:00 node /repo/node_modules/.bin/next dev-server --port 3000
960035 1 ?? 99.0 1.0 10:16 /x/bin/python -m pytest tests -q --basetemp=/private/tmp/claude-501/-Users-me/abc/scratchpad/pt
960036 1 ?? 99.0 1.0 45:00 bun test --watch /Users/me/GitHub/app
960037 1 ?? 0.0 0.1 29-09:29:30 bash -c while true; do sleep 0.2; done
960038 1 ?? 0.0 0.1 03:00:00 /usr/sbin/cfprefsd agent
960039 4242 ttys005 0.0 0.1 00:01 vim notes.txt
960040 1 ?? 0.0 0.1 03:00:00 npm  exec  mcp-twospaces
960041 1 ?? 0.0 0.1 03:00:00 node   /x/y/mcp-server-spaces/index.js
  960042     1 ??  0.0  0.1    03:00:00 npx -y padded-mcp-server
960043 4242 ? 0.0 0.1 08:00:00 npm exec mcp-qtty

960044 4242 ?? 0.0 0.1 05:00:00 npm exec mcp-fresh
960045 1 ?? 0.0 0.1 00:10 node /usr/local/bin/codex
EOF

want="960001 960003 960005 960006 960007 960008 960009 960011 960012 960014 960015 960016 960018 960019 960020 960025 960026 960028 960040 960041 960042 960043 960045 "
got="$(run_monitor "$T")"
if [ "$got" = "$want" ]; then
  ok "the table that walks every branch signals the pids origin/main signalled"
else
  bad "signalled pids changed: got [$got] want [$want]"
fi
# 960045 is a bare `codex` that leads its own group: the fallback scan rebuilds the command with a trailing
# space, so its `$` alternative cannot match there and only the group scan takes this row. A group scan that
# skipped every leader would leave the list above one pid short and this line out of the log.
if grep -q 'KILL group PGID=960045 ' "$tmp/home/.cc-reaper/logs/monitor.log" 2>/dev/null; then
  ok "the group scan, and not the fallback, took the group led by a bare codex"
else
  bad "no 'KILL group PGID=960045' line in the monitor's log"
fi
if [ ! -s "$tmp/unstubbed" ]; then
  ok "every ps call the monitor made is one the table answers"
else
  bad "unstubbed ps calls: $(tr '\n' ';' < "$tmp/unstubbed")"
fi

# ── 2. the runs do not grow with the process count ───────────────────────────
quiet() {
  local n="$1" i=0
  : > "$tmp/quiet"
  while [ "$i" -lt "$n" ]; do
    printf '%d 1 ?? 0.0 0.1 03:00:00 /usr/libexec/daemon-%d --flag value\n' "$((970000 + i))" "$i" >> "$tmp/quiet"
    i=$((i + 1))
  done
}
quiet 50;  got50="$(run_monitor "$tmp/quiet")";  runs50="$(runs)"
quiet 500; got500="$(run_monitor "$tmp/quiet")"; runs500="$(runs)"
[ -z "$got50$got500" ] && ok "a table of daemons signals nothing" || bad "a table of daemons signalled [$got50$got500]"
if [ "$runs500" -le 12 ]; then
  ok "500 orphan daemons cost $runs500 awk, grep and ps runs"
else
  bad "500 orphan daemons cost $runs500 awk, grep and ps runs (limit 12)"
fi
if [ "$runs50" = "$runs500" ]; then
  ok "50 and 500 processes cost the same number of runs ($runs50)"
else
  bad "the runs grow with the process count: $runs50 at 50, $runs500 at 500"
fi

# ── 3. every selector alternative carries one of the skip's words ────────────
if python3 - "$MON" <<'PY'
import re, sys
src = open(sys.argv[1]).read()
m = re.search(r"^_CC_MON_SCAN_RE='([^']+)'", src, re.M)
if not m:
    sys.exit("no _CC_MON_SCAN_RE in the monitor")
words = m.group(1).split("|")
if any(re.search(r"[^A-Za-z0-9_-]", w) or len(w) < 3 for w in words):
    sys.exit(f"a scan word is not a plain word: {words}")
def alternatives(pattern):
    out, depth, cur = [], 0, ""
    for ch in pattern:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "|" and depth == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    return out + [cur]
def required(alt):
    # The text every match of this alternative must hold, as a list of pieces: a group, a class, `.` and a
    # letter that `?`, `*` or `{` makes optional are cut out, since a word found only there proves nothing.
    out, cur, depth, i = [], "", 0, 0
    while i < len(alt):
        ch = alt[i]
        nxt = alt[i + 1] if i + 1 < len(alt) else ""
        if ch == "\\" and nxt:
            if depth == 0:
                cur += nxt
            i += 2
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
            out.append(cur); cur = ""
            if nxt and nxt in "?*+{":
                i += 1
        elif depth == 0:
            if nxt and nxt in "?*{":
                out.append(cur); cur = ""
                i += 1
            elif ch in ".^$+|":
                out.append(cur); cur = ""
            else:
                cur += ch
        i += 1
    return out + [cur]
def carries(alt, names):
    return any(w in piece for piece in required(alt) for w in names)
def body(name):
    b = re.search(r"^%s\(\) \{\n(.*?)^\}" % re.escape(name), src, re.M | re.S)
    if not b:
        sys.exit(f"no function {name}")
    return b.group(1)
selectors = ["is_existing_orphan_cmd", "is_agent_browser_cmd", "is_puppeteer_chrome_cmd", "is_codex_agent_cmd", "is_agent_mcp_cmd"]
candidate = body("is_cleanup_candidate")
called = set(re.findall(r"\b(is_[a-z_]+_cmd)\b", candidate))
if called != set(selectors) | {"is_protected_cmd"}:
    sys.exit(f"is_cleanup_candidate calls {sorted(called)}: a new selector needs its scan word and a line here")
if re.search(r"\bgrep\b|\bhas_user_rule\b|=~", candidate):
    sys.exit("is_cleanup_candidate selects by something other than the five selectors: the scan words do not cover it")
SELECT = re.compile(r'  echo "\$cmd" \| grep -qE "([^"]+)"\n\Z')
REFUSE = re.compile(r'  if echo "\$cmd" \| grep -qE "[^"]+"; then\n    return 1\n  fi\n')
bad = []
for name in selectors:
    text = body(name).replace("  local cmd=$1\n", "", 1)
    got = SELECT.search(text)
    if not got or REFUSE.sub("", text[:got.start()]):
        sys.exit(f"{name}: not `local cmd`, refusals that return 1, then one selecting grep; this check cannot read it")
    for alt in alternatives(got.group(1)):
        if not carries(alt, words):
            bad.append(f"{name}: {alt}")
leader = re.search(r'leader_cmd" \| grep -qE "([^"]+)"', src)
if not leader:
    sys.exit("no group-leader pattern found")
lm = re.search(r"^_CC_MON_LEADER_RE='([^']+)'", src, re.M)
if not lm:
    sys.exit("no _CC_MON_LEADER_RE in the monitor")
lwords = lm.group(1).split("|")
for alt in alternatives(leader.group(1)):
    if not carries(alt, lwords):
        bad.append(f"group leader: {alt}")
for alt, names, want in (("npx.*(mcp|foo)-server", words, False), ("codex?", words, False), ("node.*mcp*", words, False),
                         ("[m]cp-x", words, False), ("npx.*mcp-server", words, True), ("worker-service\\.cjs", words, True),
                         ("/codex/codex( --yolo| resume|$)", lwords, True), ("a(mcp)+b", words, False)):
    if carries(alt, names) != want:
        sys.exit(f"this check reads {alt!r} wrongly")
if bad:
    sys.exit("no scan word in: " + "; ".join(bad))
PY
then
  ok "every selector alternative contains a scan word"
else
  bad "a selector alternative has no scan word (see above)"
fi

if [ "$failures" -eq 0 ]; then
  echo "monitor-scan-forks: all tests passed"
else
  echo "monitor-scan-forks: $failures failure(s)"
  exit 1
fi
