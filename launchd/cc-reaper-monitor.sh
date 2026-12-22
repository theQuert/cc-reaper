#!/bin/bash
# cc-reaper orphan monitor — lightweight alternative to proc-janitor
# Runs periodically via macOS LaunchAgent to detect and kill orphaned
# Claude Code processes (PPID=1, reparented to launchd).
#
# Zero dependencies — no Homebrew, no Rust, just bash + launchd.

LOG_DIR="$HOME/.cc-reaper/logs"
LOG_FILE="$LOG_DIR/monitor.log"
mkdir -p "$LOG_DIR"

# Bound a log to one live file plus one previous generation. Copy-then-truncate
# rather than rename: truncating keeps the inode, so the descriptor launchd
# opened for StandardOutPath stays valid and keeps appending to the live file.
_cc_mon_bound_log() {
  local file=$1 max=${2:-1048576} size=""
  [ -f "$file" ] || return 0
  size=$(wc -c < "$file" 2>/dev/null | tr -d ' ')
  [ -n "$size" ] && [ "$size" -gt "$max" ] || return 0
  cp -f "$file" "$file.old" 2>/dev/null && : > "$file" 2>/dev/null
  return 0
}

for _cc_l in "$LOG_FILE" "$LOG_DIR/launchd-stdout.log" "$LOG_DIR/launchd-stderr.log"; do
  _cc_mon_bound_log "$_cc_l"
done

log() {
  echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG_FILE"
}

rules_file() {
  if [ -n "${CC_REAPER_RULES_FILE:-}" ]; then
    echo "$CC_REAPER_RULES_FILE"
  elif [ -n "${HOME:-}" ]; then
    echo "$HOME/.cc-reaper/process-rules.tsv"
  else
    return 1
  fi
}

# User rules are case-insensitive literal command substrings, never regexes.
has_user_rule() {
  local policy=$1
  local cmd=$2
  local file=""
  file=$(rules_file) || return 1
  [ -r "$file" ] || return 1
  awk -F '\t' -v policy="$policy" -v cmd="$cmd" '
    NF == 2 && ($1 == "protect" || $1 == "cleanup") && length($2) >= 3 && length($2) <= 128 {
      if ($1 == policy && index(tolower(cmd), tolower($2)) > 0) found=1
    }
    END { exit !found }
  ' "$file"
}

protected_pattern() {
  echo "node.*(dev-server|http-server|next.*server)|pm2|npm exec @supabase|mcp-server-supabase|supabase.*mcp|npm exec @stripe|@stripe/mcp|mcp-server-stripe|stripe.*mcp|claude-mem|chroma-mcp|context7|context7-mcp|chrome-devtools-mcp|mcp-remote|sequentialthinking|sequential-thinking|codex.*mcp|ChatGPT\\.app|cmux\\.app|Bitdefender|mdworker|mds_stores"
}

is_protected_cmd() {
  local cmd=$1
  echo "$cmd" | grep -qE "$(protected_pattern)" || has_user_rule protect "$cmd"
}

# BEGIN never-kill (byte-identical in shell/claude-cleanup.sh, launchd/cc-reaper-monitor.sh and
# hooks/stop-cleanup-orphans.sh; tests/never-kill.sh compares them)
# CC_NEVER_KILL_PIDS names processes cc-reaper never signals, nor any process descended from
# one. Unset, the host's default list applies; set it empty to protect no pid. Exit 0 means
# "never signal this pid". An unreadable process table cannot prove the ancestry, so it
# protects too: the two mistakes are not symmetric, and a skipped kill is retried next run.
# CC_NEVER_KILL_PPID_FILE (pid ppid rows) replaces the process table for tests.
_cc_reaper_never_kill() {
  local list="${CC_NEVER_KILL_PIDS-70987 4565}" table=""
  case "$list" in *[0-9]*) ;; *) return 1 ;; esac
  if [ -n "${CC_NEVER_KILL_PPID_FILE:-}" ]; then
    table=$(cat "$CC_NEVER_KILL_PPID_FILE" 2>/dev/null)
  else
    table=$(command ps -axo pid=,ppid= 2>/dev/null)
  fi
  printf '%s\n' "$table" | command awk -v pid="$1" -v list="$list" '
    BEGIN { n = split(list, l, /[^0-9]+/); for (i = 1; i <= n; i++) if (l[i] != "") keep[l[i] + 0] = 1 }
    $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ { parent[$1 + 0] = $2 + 0; rows++ }
    END {
      p = pid + 0
      if (p in keep || !rows) exit 0
      for (d = 0; d < 512 && p > 1; d++) { if (p in keep) exit 0; if (!(p in parent)) exit 1; p = parent[p] }
      exit 1
    }'
  # Only awk's own "not protected" (1) lets a signal through; awk failing to run protects.
  [ "$?" -ne 1 ]
}
# END never-kill

# Re-check user policy at the signal boundary so scheduled cleanup cannot race
# a rule edit or bypass protection through a later fallback/SIGKILL path. Every
# signal this monitor sends, group, pattern and SIGKILL alike, comes through here,
# so the never-kill list is honoured once, at the boundary.
terminate_unless_user_protected() {
  local pid=$1
  local signal=${2:-}
  local cmd=""
  if _cc_reaper_never_kill "$pid"; then
    log "never-kill $pid"
    return 1
  fi
  cmd=$(ps -o command= -p "$pid" 2>/dev/null)
  has_user_rule protect "$cmd" && return 1
  if [ -n "$signal" ]; then
    kill "$signal" "$pid" 2>/dev/null
  else
    kill "$pid" 2>/dev/null
  fi
}

agent_stale_seconds() {
  local minutes=${CC_AGENT_STALE_MINUTES:-360}
  if ! echo "$minutes" | grep -qE '^[0-9]+$' || [ "$minutes" -eq 0 ]; then
    minutes=360
  fi
  echo $((minutes * 60))
}

etime_to_seconds() {
  local etime=${1// /}
  local days=0
  local time_part=$etime
  if [[ "$time_part" == *-* ]]; then
    days=${time_part%%-*}
    time_part=${time_part#*-}
  fi

  local a="" b="" c=""
  local has_b=0 has_c=0
  IFS=: read -r a b c <<< "$time_part"
  [ -n "$b" ] && has_b=1
  [ -n "$c" ] && has_c=1
  # Bash arithmetic treats a leading zero as octal. `ps` emits HH:MM:SS with
  # zero-padded fields, so 08:... and 09:... used to abort the monitor instead
  # of returning an elapsed time. Force decimal before doing any arithmetic.
  [ -n "$a" ] && a=$((10#$a)) || a=0
  [ -n "$b" ] && b=$((10#$b)) || b=0
  [ -n "$c" ] && c=$((10#$c)) || c=0
  [ -n "$days" ] && days=$((10#$days)) || days=0
  if [ "$has_c" -eq 1 ]; then
    echo $((days * 86400 + a * 3600 + b * 60 + c))
  elif [ "$has_b" -eq 1 ]; then
    echo $((days * 86400 + a * 60 + b))
  else
    echo $((days * 86400 + a))
  fi
}

is_stale_etime() {
  local etime=$1
  local seconds=$(etime_to_seconds "$etime")
  [ "$seconds" -ge "$(agent_stale_seconds)" ]
}

is_detached_or_orphan() {
  local ppid=$1
  local tty=$2
  [ "$ppid" = "1" ] || [ "$tty" = "??" ] || [ "$tty" = "?" ]
}

is_agent_browser_cmd() {
  local cmd=$1
  echo "$cmd" | grep -qE "agent-browser-darwin-arm64|Google Chrome for Testing.*agent-browser-chrome-|agent-browser-chrome-"
}

is_puppeteer_chrome_cmd() {
  local cmd=$1
  echo "$cmd" | grep -qE "puppeteer_dev_chrome_profile-"
}

is_codex_agent_cmd() {
  local cmd=$1
  if echo "$cmd" | grep -qE "codex app-server|app-server-broker"; then
    return 1
  fi
  echo "$cmd" | grep -qE "node /usr/local/bin/codex( --yolo| resume|$)|@openai/codex.*/codex/codex( --yolo| resume|$)|/codex/codex( --yolo| resume|$)"
}

is_agent_mcp_cmd() {
  local cmd=$1
  echo "$cmd" | grep -qE "npm exec @upstash/context7-mcp|context7-mcp|chrome-devtools-mcp|npm exec mcp-remote|mcp-remote|npm exec mcp-|npx.*mcp-server"
}

is_existing_orphan_cmd() {
  local cmd=$1
  echo "$cmd" | grep -qE "claude.*stream-json|node.*mcp-server|npx.*mcp-server|npm exec.*mcp-server|worker-service\.cjs|bun.*worker-service|node.*claude.*subagent"
}

# stima-api#14336: the words a command line must hold for a selector below to match it; every alternative of
# every selector pattern contains one (tests/monitor-scan-forks.sh holds that, so a pattern added without its
# word fails there). The scans skip, with shell builtins only, each line that holds none: a process the monitor
# will not signal costs no process. Measured 2026-12-22 on 592 processes and 350 orphan group leaders: about
# 17,000 process starts a run before, under 300 after.
_CC_MON_SCAN_RE='stream-json|mcp|worker-service|subagent|agent-browser|puppeteer_dev_chrome_profile-|codex'
_CC_MON_LEADER_RE='stream-json|codex'

is_cleanup_candidate() {
  local ppid=$1
  local tty=$2
  local etime=$3
  local cmd=$4

  is_protected_cmd "$cmd" && return 1

  if is_existing_orphan_cmd "$cmd"; then
    [ "$ppid" = "1" ] && return 0
  fi

  if is_agent_browser_cmd "$cmd" || is_puppeteer_chrome_cmd "$cmd"; then
    [ "$ppid" = "1" ] || is_stale_etime "$etime"
    return
  fi

  if is_codex_agent_cmd "$cmd" || is_agent_mcp_cmd "$cmd"; then
    [ "$ppid" = "1" ] || { is_detached_or_orphan "$ppid" "$tty" && is_stale_etime "$etime"; }
    return
  fi

  return 1
}

kill_group_filtered() {
  local pgid=$1
  local killed=0
  while IFS= read -r pid; do
    [ -z "$pid" ] && continue
    local pid_cmd
    pid_cmd=$(ps -o command= -p "$pid" 2>/dev/null)
    is_protected_cmd "$pid_cmd" && continue
    terminate_unless_user_protected "$pid" && killed=$((killed + 1))
  done < <(ps -eo pid,pgid 2>/dev/null | awk -v pgid="$pgid" '$2 == pgid {print $1}')
  echo "$killed"
}

if [ "${CC_REAPER_MONITOR_SOURCE_ONLY:-0}" = "1" ]; then
  return 0 2>/dev/null || exit 0
fi

# ─── PGID-based cleanup (primary) ────────────────────────────────────────────
# Find orphaned process groups whose leader has PPID=1 and contain Claude/Codex processes.
# Kill entire group at once — catches siblings that pattern matching might miss.
killed_pgids=()
orphan_pgids=$(ps -eo pid,ppid,pgid 2>/dev/null | awk '$1 == $3 && $2 == 1 {print $3}' | sort -u)
# One read of the table names the pids whose command line holds a leader word; a group led by any other
# pid cannot match the leader pattern below and is skipped without a `ps` of its own.
leader_maybe=" "
while read -r _cc_lp _cc_x _cc_x _cc_x _cc_x _cc_x _cc_lc; do
  [[ "$_cc_lc" =~ $_CC_MON_LEADER_RE ]] && leader_maybe="$leader_maybe$_cc_lp "
done < <(ps -eo pid=,ppid=,tty=,%cpu=,%mem=,etime=,command= 2>/dev/null)
for pgid in $orphan_pgids; do
  case "$leader_maybe" in *" $pgid "*) ;; *) continue ;; esac
  # SAFETY: Only kill groups whose leader is a Claude/Codex agent process.
  # Never match by group membership — that risks killing Chrome, Cursor, or other apps
  # whose process groups happen to contain a "claude" or "mcp" subprocess.
  leader_cmd=$(ps -o command= -p "$pgid" 2>/dev/null)
  if ! echo "$leader_cmd" | grep -qE "claude.*stream-json|node /usr/local/bin/codex( --yolo| resume|$)|@openai/codex.*/codex/codex( --yolo| resume|$)|/codex/codex( --yolo| resume|$)"; then
    continue
  fi
  group_info=$(ps -eo pid,pgid,%cpu,%mem,command 2>/dev/null | awk -v pgid="$pgid" '$2 == pgid {printf "PID=%s CPU=%s%% MEM=%s%% ", $1, $3, $4}')
  killed_in_group=$(kill_group_filtered "$pgid")
  if [ "$killed_in_group" -gt 0 ]; then
    log "KILL group PGID=$pgid ($group_info)"
    killed_pgids+=("$pgid")
  fi
done

# ─── Pattern-based fallback ──────────────────────────────────────────────────
# Catches processes that escaped their process group (e.g., called setsid())
count=${#killed_pgids[@]}
kill_pids=()

while IFS= read -r line; do
  [ -z "$line" ] && continue
  [[ "$line" =~ $_CC_MON_SCAN_RE ]] || continue
  pid=$(echo "$line" | awk '{print $1}')
  ppid=$(echo "$line" | awk '{print $2}')
  tty=$(echo "$line" | awk '{print $3}')
  cpu=$(echo "$line" | awk '{print $4}')
  mem=$(echo "$line" | awk '{print $5}')
  etime=$(echo "$line" | awk '{print $6}')
  cmd=$(echo "$line" | awk '{for(i=7;i<=NF;i++) printf "%s ", $i; print ""}')

  if is_cleanup_candidate "$ppid" "$tty" "$etime" "$cmd"; then
    # Skip if already killed via PGID
    already_killed=false
    if [ ${#killed_pgids[@]} -gt 0 ]; then
      pid_pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ')
      for kpgid in "${killed_pgids[@]}"; do
        [ "$pid_pgid" = "$kpgid" ] && already_killed=true && break
      done
    fi
    $already_killed && continue

    if terminate_unless_user_protected "$pid"; then
      short_cmd=$(echo "$cmd" | head -c 100)
      log "KILL agent/orphan PID=$pid CPU=${cpu}% MEM=${mem}% ELAPSED=$etime CMD=$short_cmd"
      kill_pids+=("$pid")
      count=$((count + 1))
    fi
  fi
done < <(ps -eo pid=,ppid=,tty=,%cpu=,%mem=,etime=,command= 2>/dev/null)

# ─── No CPU-based selection ─────────────────────────────────────────────────
# Being orphaned and hot does not make a process a candidate. Background test runs,
# builds and experiments started from Claude Code are both, and their command lines
# carry /private/tmp/claude-501/ scratchpad paths: every kill a name-substring
# "runaway override" here logged on 2026-09-10/11 was a pytest run or a scratchpad
# script. A stuck *shared* service is claude-guard's runaway phase's to signal - the
# guard LaunchAgent runs it every 10 minutes through the single protection
# classification, after CC_RUNAWAY_MIN minutes. Do not add a CPU pass back here: a
# second, name-based selector is the drift the protection classes removed.

if [ "$count" -eq 0 ]; then
  exit 0
fi

# Wait briefly then SIGKILL any survivors
sleep 3
for pgid in "${killed_pgids[@]}"; do
  # Check if any process in the group survived
  survivors=$(ps -eo pid,pgid 2>/dev/null | awk -v pgid="$pgid" '$2 == pgid {print $1}')
  for pid in $survivors; do
    pid_cmd=$(ps -o command= -p "$pid" 2>/dev/null)
    is_protected_cmd "$pid_cmd" && continue
    if terminate_unless_user_protected "$pid" -9; then
      log "SIGKILL PID=$pid from group PGID=$pgid"
    fi
  done
done
for pid in "${kill_pids[@]}"; do
  if kill -0 "$pid" 2>/dev/null; then
    pid_cmd=$(ps -o command= -p "$pid" 2>/dev/null)
    is_protected_cmd "$pid_cmd" && continue
    if terminate_unless_user_protected "$pid" -9; then
      log "SIGKILL PID=$pid (did not respond to SIGTERM)"
    fi
  fi
done

log "Cleaned $count orphan process group(s)/process(es)"
