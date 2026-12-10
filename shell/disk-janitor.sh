#!/usr/bin/env bash
# disk-janitor: disk-space cleanup and monitoring for cc-reaper.
#
# Can be sourced for the _cc_dj_* functions or executed directly:
#   bash shell/disk-janitor.sh --check
#   bash shell/disk-janitor.sh --clean

_cc_dj_usage() {
  cat <<'EOF'
Usage: disk-janitor --check | --clean | --retention | --retention-report

Disk space monitoring and rebuildable-cache cleanup for cc-reaper.

Modes:
  --check   Measure disk free %, detect TM snapshot pins, notify when below
            threshold (cooldown-gated). Also reclaims, each item only once it is
            proved abandoned: orphaned headless Chrome, unreferenced cdp-* profiles,
            idle wrangler logs, unheld Chrome code-sign clones, and (once a day)
            Docker builder cache unused for 24 hours.
  --retention         Run the host retention rules now, each in its own mode.
  --retention-report  The same, every rule forced to shadow: report bytes, delete nothing.
  --clean   Delete rebuildable caches, prune Docker builder cache unused for
            168 hours, and thin TM snapshots when below threshold. Never
            removes images, containers or volumes.

Options:
  -h, --help  Show this help

Environment:
  CC_DJ_DISK_MIN_PCT    Minimum free disk % before action (default: 15)
  CC_DJ_TRIM_WORKTREES   Set to 0 to disable pressure trimming of ignored regenerable
                         worktree directories (default: 1)
  CC_DJ_COOLDOWN_SECS   Seconds between repeat --check notifications (default: 3600)
  CC_DJ_LOG             Log file path (default: ~/.cc-reaper/logs/disk-janitor.log)
  CC_DJ_STATE_DIR       State directory path (default: ~/.cc-reaper/state/)
  CC_DJ_CONFIG          Overrides sourced first (default: ~/.cc-reaper/disk-janitor.conf)
  CC_DJ_GO_CACHE_TRIM_DAYS  --clean deletes go build cache entries unused this many days (default: 3);
                        `off` when another reclaimer on the host owns that cache
  CC_DJ_NPM_CACHE       `off` stops --clean running `npm cache clean --force` (default: on)
  CC_DJ_NPX_TRIM_DAYS   --clean removes ~/.npm/_npx installs unused this many days, or `off` (default: 14)
  CC_DJ_GO_MODCACHE     `off` stops --clean running `go clean -modcache` under disk pressure (default: on)
  CC_DJ_HOST_TEMP_REAP  Set to 0 to stop --check reclaiming host temp (default: 1)
  CC_DJ_HOST_TEMP_IDLE_MINUTES  Idle minutes before a temp item is reclaimed (default: 60, min 30)
  CC_DJ_CHROME_CLONE_MIN_AGE_DAYS  Minimum age of a removed code-sign clone (default: 1)
  CC_DJ_BUILDER_PRUNE_UNTIL  Daily --check builder prune filter, or `off` (default: 24h)
  CC_DJ_DEV_SERVER_REAP off, report or apply: dev servers serving nothing (default: report)
  CC_DJ_DEV_SERVER_MIN_HOURS  Never judge a dev server younger than this (default: 6)
  CC_DJ_ORPHAN_PROC_REAP off, report or apply: processes of dead Claude sessions, and a live session's stale wait-loop shells (default: report)
  CC_DJ_ORPHAN_PROC_LOOP_HOURS  A live session's wait-loop shell older than this is stopped (default: 24)
  CC_DJ_ORPHAN_PROC_SPIN_MINUTES  So is one whose loop body runs nothing, after this (default: 10)
  CC_DJ_PROC_AGE_BOUND  off, shadow or apply: the age bound of the orphan reaper (stima-api#12429): a workflow
                        step past 6 h with no run in progress, a live-owner tree or a dev server past 72 h with no
                        sign of use, named WOULD-REAP in shadow and stopped in apply; old trees no class covers are
                        listed; any value but off or apply is shadow (default: apply)
  CC_DJ_ACT_FREE_GB     --check acts below this many free GB, or `off` (default: 30)
  CC_DJ_ACT_COOLDOWN_SECS  Seconds between two low-disk actions (default: 10800)
  CC_DJ_ACT_LOW_FREE_GB    Under this many free GB the shorter cooldown below applies (default: 20,
                           the CI heavy-slot floor)
  CC_DJ_ACT_LOW_COOLDOWN_SECS  Cooldown under that floor, never longer than the one above
                           (default: 3300: an hour less the minutes an hourly check spends before it
                           acts, so every hourly check can act; drops of 29 GB/hour were seen)
  CC_DJ_ACT_GO_CACHE_HOOK  Go cache pressure trim the act runs with --go-cache (default:
                           ~/.cc-reaper/reclaim-byproducts.sh); missing is an ERROR line, not a skip
  CC_DJ_ACT_TEMPLATES_PRUNE_DAYS  The act drops node_modules templates unused this many days, or `off`
                           (default: 7); see CC_DJ_NEW_STEPS_MODE
  CC_DJ_ACT_TEMPLATE_SCRIPT  node-modules-template.sh, the templates' owner; the step needs it present
                           (default: ~/.claude/hooks/node-modules-template.sh)
  CC_DJ_TEMPLATE_STORE  The template store (default: $NODE_MODULES_TEMPLATE_STORE or
                           ~/.claude/node-modules-templates)
  CC_DJ_TEMPLATE_DAILY  auto, spotcheck or off: once a day --check drops templates unused
                           CC_DJ_TEMPLATE_DAILY_DAYS (7) days and keeps at most CC_DJ_TEMPLATE_CAP (4),
                           least recently used first, each only after a fresh lsof +D (default: auto)
  CC_DJ_GO_BUILD_MAX_AGE_MIN  When the step runs (see CC_DJ_GO_BUILD_FREE_GB), it deletes go build cache
                           entries (regular files in the 00..ff subdirectories) unused this many
                           minutes, rule go-build-age, or `off` (default: 120, minimum 60: Go
                           refreshes a used entry's mtime at most hourly); see CC_DJ_NEW_STEPS_MODE
  CC_DJ_GO_BUILD_DIR    The go build cache that step trims (default: `go env GOCACHE`)
  CC_DJ_GO_BUILD_CAP_GB  The go-build-age step also runs, whatever the free space, when the cache is
                           over this many GB (decimals allowed; measured with a bounded `du -sk`),
                           or `off` (default: 8)
  CC_DJ_GO_BUILD_FREE_GB  ... and when free space is under this many GB, a soft floor above
                           CC_DJ_ACT_LOW_FREE_GB, or `off` (default: 35). Both obey
                           CC_DJ_NEW_STEPS_MODE: spotcheck (default) logs decision=would-remove
                           and deletes nothing.
  CC_DJ_NEW_STEPS_MODE  spotcheck or auto (default: spotcheck) for deletion steps added to the act
                           after 2026-10-24: spotcheck logs what it would remove, with size (and,
                           for templates, a per-path lsof result) to CC_DJ_SPOTCHECK_LOG and deletes
                           nothing; auto deletes templates only when a fresh lsof shows them unheld,
                           and go build cache entries by age alone (Go tolerates a deleted entry).
                           Never under the trees of the homepage, uiux or verify-signin-redesign
                           sessions.
  CC_DJ_SPOTCHECK_LOG   Spot-check log (default: ~/.cc-reaper/logs/spotcheck-disk-janitor.log)
  CC_DJ_SESSIONS_DIR    Where live session JSON is read to find protected trees (default: ~/.claude/sessions)
  CC_DJ_ACT_TRIM_SECONDS   Bound on the worktree regenerable trim it runs (default: 900); the
                           janitor gets half of it as CC_WJ_SWEEP_BUDGET_SECONDS
  CC_DJ_ALERT_ISSUE     owner/repo#N to comment on after acting; unset = log only
  CC_DJ_RETENTION       on or off: the host retention rules below (default: on); every rule has
                        CC_DJ_RET_<RULE>_MODE = apply | shadow | off (a bad value reads as shadow):
                        GCLOUD (apply; files under ~/.config/gcloud/logs older than _DAYS, 14),
                        RELEASE (apply; ~/.claude/jobs/release-owner run dirs past the newest _KEEP, 5,
                        never one modified within _RECENT_HOURS, 24), SCRATCH (shadow; session
                        scratchpads quiet _DAYS, 3, with no live session), PROJECTS (shadow; transcripts
                        of worktrees that no longer exist, quiet _DAYS, 7), GOCACHE (apply; `go clean
                        -cache` under _ACT_GB free, default CC_RW_DISK_ACT_GB, at most once per
                        _INTERVAL_SECONDS), EVIDENCE (shadow; helmway-evidence dirs of closed issues, handoffs i<N> dirs of closed
                        issues quiet _DAYS, 7; ~/.codex/worktrees entries that are clean with every commit
                        on a remote and ~/.codex/archived_sessions entries, none held by a process; _CODEX_DAYS, 0,
                        is the age for ~/.codex paths), DEV (shadow; dev servers 168 h old in a merged
                        or idle worktree with no live Claude owner), SUBAGENTS (always on, no mode; `--retention-report` is its dry run; subagent transcripts
                        under CC_DJ_RET_SUBAGENTS_DIR, default ~/.claude/projects, older than the
                        cleanupPeriodDays of CC_DJ_RET_SUBAGENTS_SETTINGS, default ~/.claude/settings.json,
                        of a named, unprotected parent session and held by no process).
                        CC_DJ_RET_BUDGET_SECONDS bounds a run.
  CC_DJ_GROWTH_TARGETS  Growth targets for --check (default: ~/.cc-reaper/growth-targets.tsv)
  CC_DJ_GROWTH_INTERVAL_HOURS / _BUDGET_SECONDS / _WINDOW_HOURS / _ALERT_GB / _KEY_TIMEOUT
                        Sampling interval per target (6), time budget per run (240),
                        growth window (24), default alert GB (5), per-target timeout (900)
EOF
}

# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------
# Operator overrides. The template writes `: "${NAME:=value}"`, so an explicit environment
# value still wins over the file.
_cc_dj_config_file="${CC_DJ_CONFIG:-$HOME/.cc-reaper/disk-janitor.conf}"
if [ -r "$_cc_dj_config_file" ]; then . "$_cc_dj_config_file"; fi
unset _cc_dj_config_file
CC_DJ_DISK_MIN_PCT="${CC_DJ_DISK_MIN_PCT:-15}"
CC_DJ_TRIM_WORKTREES="${CC_DJ_TRIM_WORKTREES:-1}"
CC_DJ_COOLDOWN_SECS="${CC_DJ_COOLDOWN_SECS:-3600}"
CC_DJ_GO_CACHE_TRIM_DAYS="${CC_DJ_GO_CACHE_TRIM_DAYS:-3}"
CC_DJ_NPM_CACHE="${CC_DJ_NPM_CACHE:-on}"
CC_DJ_NPX_TRIM_DAYS="${CC_DJ_NPX_TRIM_DAYS:-14}"
CC_DJ_GO_MODCACHE="${CC_DJ_GO_MODCACHE:-on}"
CC_DJ_HOST_TEMP_REAP="${CC_DJ_HOST_TEMP_REAP:-1}"
CC_DJ_HOST_TEMP_IDLE_MINUTES="${CC_DJ_HOST_TEMP_IDLE_MINUTES:-60}"
CC_DJ_DEV_SERVER_REAP="${CC_DJ_DEV_SERVER_REAP:-report}"
CC_DJ_DEV_SERVER_MIN_HOURS="${CC_DJ_DEV_SERVER_MIN_HOURS:-6}"
CC_DJ_ORPHAN_PROC_REAP="${CC_DJ_ORPHAN_PROC_REAP:-report}"
CC_DJ_ORPHAN_PROC_LOOP_HOURS="${CC_DJ_ORPHAN_PROC_LOOP_HOURS:-24}"
CC_DJ_ORPHAN_PROC_SPIN_MINUTES="${CC_DJ_ORPHAN_PROC_SPIN_MINUTES:-10}"
CC_DJ_PROC_AGE_BOUND="${CC_DJ_PROC_AGE_BOUND:-apply}"
CC_DJ_CHROME_CLONE_MIN_AGE_DAYS="${CC_DJ_CHROME_CLONE_MIN_AGE_DAYS:-1}"
CC_DJ_BUILDER_PRUNE_UNTIL="${CC_DJ_BUILDER_PRUNE_UNTIL:-24h}"
CC_DJ_ACT_FREE_GB="${CC_DJ_ACT_FREE_GB:-30}"
CC_DJ_ACT_COOLDOWN_SECS="${CC_DJ_ACT_COOLDOWN_SECS:-10800}"
# Below the CI heavy-slot floor a 3h cooldown is too slow: a 29 GB/hour drop was measured
# (stima-api#5886). 3300, not 3600: --check runs every 3600s and stamps the cooldown part-way
# through, so a 3600 cooldown would skip every second hourly check.
CC_DJ_ACT_LOW_FREE_GB="${CC_DJ_ACT_LOW_FREE_GB:-20}"
CC_DJ_ACT_LOW_COOLDOWN_SECS="${CC_DJ_ACT_LOW_COOLDOWN_SECS:-3300}"
CC_DJ_ACT_TEMPLATES_PRUNE_DAYS="${CC_DJ_ACT_TEMPLATES_PRUNE_DAYS:-7}"
CC_DJ_TEMPLATE_DAILY="${CC_DJ_TEMPLATE_DAILY:-auto}"
CC_DJ_TEMPLATE_DAILY_DAYS="${CC_DJ_TEMPLATE_DAILY_DAYS:-7}"
CC_DJ_TEMPLATE_CAP="${CC_DJ_TEMPLATE_CAP:-4}"
# Under CC_DJ_ACT_LOW_FREE_GB the act deletes go build cache entries unused this many minutes
# (rule go-build-age; a new step, so CC_DJ_NEW_STEPS_MODE gates it).
CC_DJ_GO_BUILD_MAX_AGE_MIN="${CC_DJ_GO_BUILD_MAX_AGE_MIN:-120}"
# The same step also runs, independent of reclaim-byproducts.sh and of the low-disk act, when the go
# build cache is over a size ceiling (GB, decimals allowed; `off` disables) or free space is under
# a higher soft floor than CC_DJ_ACT_LOW_FREE_GB (GB; `off` disables). On 2026-10-24 reclaim-byproducts
# was the only trimmer of that cache and it hung for hours (stima-api#5886).
CC_DJ_GO_BUILD_CAP_GB="${CC_DJ_GO_BUILD_CAP_GB:-8}"
CC_DJ_GO_BUILD_FREE_GB="${CC_DJ_GO_BUILD_FREE_GB:-35}"
# Deletion steps added to the act run in spot-check mode (log, delete nothing) until an
# operator switches them to auto. Existing, already-automatic steps are not gated by this.
CC_DJ_NEW_STEPS_MODE="${CC_DJ_NEW_STEPS_MODE:-spotcheck}"
CC_DJ_ACT_TRIM_SECONDS="${CC_DJ_ACT_TRIM_SECONDS:-900}"
CC_DJ_ALERT_ISSUE="${CC_DJ_ALERT_ISSUE:-}"
# Host retention (stima-api#7881): see "Host retention" below. Modes are apply, shadow or off.
# Rules 1, 2 and 5 apply by default; the rest report only until the operator flips them.
CC_DJ_RETENTION="${CC_DJ_RETENTION:-on}"
CC_DJ_RET_BUDGET_SECONDS="${CC_DJ_RET_BUDGET_SECONDS:-900}"
CC_DJ_RET_GCLOUD_MODE="${CC_DJ_RET_GCLOUD_MODE:-apply}"
CC_DJ_RET_GCLOUD_DAYS="${CC_DJ_RET_GCLOUD_DAYS:-14}"
CC_DJ_RET_GCLOUD_DIR="${CC_DJ_RET_GCLOUD_DIR:-$HOME/.config/gcloud/logs}"
CC_DJ_RET_RELEASE_MODE="${CC_DJ_RET_RELEASE_MODE:-apply}"
CC_DJ_RET_RELEASE_KEEP="${CC_DJ_RET_RELEASE_KEEP:-5}"
CC_DJ_RET_RELEASE_RECENT_HOURS="${CC_DJ_RET_RELEASE_RECENT_HOURS:-24}"
CC_DJ_RET_RELEASE_DIR="${CC_DJ_RET_RELEASE_DIR:-$HOME/.claude/jobs/release-owner}"
CC_DJ_RET_SCRATCH_MODE="${CC_DJ_RET_SCRATCH_MODE:-shadow}"
CC_DJ_RET_SCRATCH_DAYS="${CC_DJ_RET_SCRATCH_DAYS:-3}"
CC_DJ_RET_SCRATCH_ROOT="${CC_DJ_RET_SCRATCH_ROOT:-/private/tmp/claude-$(id -u)}"
CC_DJ_RET_PROJECTS_MODE="${CC_DJ_RET_PROJECTS_MODE:-shadow}"
CC_DJ_RET_PROJECTS_DAYS="${CC_DJ_RET_PROJECTS_DAYS:-7}"
CC_DJ_RET_PROJECTS_DIR="${CC_DJ_RET_PROJECTS_DIR:-$HOME/.claude/projects}"
CC_DJ_RET_PROJECTS_MATCH="${CC_DJ_RET_PROJECTS_MATCH:--worktrees-}"
CC_DJ_RET_SUBAGENTS_DIR="${CC_DJ_RET_SUBAGENTS_DIR:-$HOME/.claude/projects}"
CC_DJ_RET_SUBAGENTS_SETTINGS="${CC_DJ_RET_SUBAGENTS_SETTINGS:-$HOME/.claude/settings.json}"
CC_DJ_RET_GOCACHE_MODE="${CC_DJ_RET_GOCACHE_MODE:-apply}"
CC_DJ_RET_GOCACHE_ACT_GB="${CC_DJ_RET_GOCACHE_ACT_GB:-${CC_RW_DISK_ACT_GB:-40}}"
CC_DJ_RET_GOCACHE_INTERVAL_SECONDS="${CC_DJ_RET_GOCACHE_INTERVAL_SECONDS:-86400}"
CC_DJ_RET_EVIDENCE_MODE="${CC_DJ_RET_EVIDENCE_MODE:-shadow}"
CC_DJ_RET_EVIDENCE_DAYS="${CC_DJ_RET_EVIDENCE_DAYS:-7}"
CC_DJ_RET_EVIDENCE_REPO="${CC_DJ_RET_EVIDENCE_REPO:-theQuert/stima-api}"
CC_DJ_RET_CODEX_DAYS="${CC_DJ_RET_CODEX_DAYS:-0}"
CC_DJ_RET_HELMWAY_DIR="${CC_DJ_RET_HELMWAY_DIR:-$HOME/.codex/helmway-evidence}"
CC_DJ_RET_CODEX_WORKTREES_DIR="${CC_DJ_RET_CODEX_WORKTREES_DIR:-$HOME/.codex/worktrees}"
CC_DJ_RET_CODEX_ARCHIVED_DIR="${CC_DJ_RET_CODEX_ARCHIVED_DIR:-$HOME/.codex/archived_sessions}"
CC_DJ_RET_HANDOFFS_DIR="${CC_DJ_RET_HANDOFFS_DIR:-$HOME/handoffs}"
CC_DJ_RET_DEV_MODE="${CC_DJ_RET_DEV_MODE:-shadow}"
CC_DJ_RET_DEV_MIN_AGE_HOURS="${CC_DJ_RET_DEV_MIN_AGE_HOURS:-168}"
CC_DJ_RET_DEV_IDLE_DAYS="${CC_DJ_RET_DEV_IDLE_DAYS:-7}"
CC_DJ_RET_DEV_GRACE_SECONDS="${CC_DJ_RET_DEV_GRACE_SECONDS:-10}"
CC_DJ_RET_DEV_BASE="${CC_DJ_RET_DEV_BASE:-origin/main}"
_cc_dj_dev_match_default='(?:^|[\s/])(?:next dev|next-server|\S*proxy\.mjs|vite(?: |$)|react-scripts start|webpack serve)'
CC_DJ_RET_DEV_MATCH="${CC_DJ_RET_DEV_MATCH:-$_cc_dj_dev_match_default}"
CC_DJ_LOG="${CC_DJ_LOG:-$HOME/.cc-reaper/logs/disk-janitor.log}"
CC_DJ_STATE_DIR="${CC_DJ_STATE_DIR:-$HOME/.cc-reaper/state/}"
# growth-watch.py reads its settings from the environment, and the config file sets them
# without exporting them. An unset name stays unset and the watch uses its default.
export CC_DJ_STATE_DIR CC_DJ_GROWTH_TARGETS CC_DJ_GROWTH_INTERVAL_HOURS CC_DJ_GROWTH_BUDGET_SECONDS \
  CC_DJ_GROWTH_WINDOW_HOURS CC_DJ_GROWTH_ALERT_GB CC_DJ_GROWTH_KEY_TIMEOUT
# Abandoned scratch checkouts under the shared temp directory. Agents and review
# sessions copy or clone a repository there and nothing ever revisits it; measured
# 2026-08-31 on one host, twelve of them between 484 MB and 1.3 GB, 5.7 GB in total,
# the oldest three days untouched. macOS does not clear `/private/tmp` on any
# schedule a developer machine reaches - the periodic scripts are off by default and
# the boot-time sweep does not run on a host that stays up.
CC_DJ_TMP_DIRS="${CC_DJ_TMP_DIRS:-/private/tmp}"
# Applied to the whole SUBTREE, not to the top-level directory entry - see the
# staleness gate for why the difference is the whole finding.
CC_DJ_TMP_AGE_DAYS="${CC_DJ_TMP_AGE_DAYS:-3}"
# Below this a directory is not worth the risk of being wrong about it.
CC_DJ_TMP_MIN_MB="${CC_DJ_TMP_MIN_MB:-100}"
# Report only, unless an operator opts in. Every other `--clean` target is a NAMED
# cache at a KNOWN path whose owner documents how to rebuild it. This one is a
# heuristic over a world-writable directory, and age plus size plus "no open handle"
# does not establish that something is an abandoned checkout: an old application
# directory, an archive, a database, a mounted data directory all satisfy it. So the
# default is the half that cannot be wrong - say what is there, let a human decide -
# and the weekly unattended agent never deletes here unless told to.
# This target REPORTS and never removes, and there is no flag to change that.
#
# Every other `--clean` target is a named cache at a known path whose owner documents
# how to rebuild it. `/private/tmp` is a heuristic over a world-writable directory,
# and age plus size plus "no open handle" does not establish that something is an
# abandoned checkout - an old application directory, an archive, a database, a
# mounted data directory all satisfy it.
#
# A deletion path was written, gated behind an opt-in, then removed. It produced
# three CRITICAL review findings and most of the rest; roughly 300 lines existed to
# make safe a code path that was off by default; and it reclaimed nothing on the host
# that motivated it - the 5.7 GB found there was removed by hand, after reading the
# report. Seeing the accumulation is the half with no failure mode.

# launchd hands an agent PATH=/usr/bin:/bin:/usr/sbin:/sbin and nothing more unless the
# plist sets it, while Homebrew and Docker Desktop install outside that set. Resolving
# tools through the inherited environment therefore reports them absent, which is a fact
# about the caller and not about the machine. Measured here 2026-08-30: a weekly clean
# skipped go, yarn, brew, bun and docker - 21 GB of go build cache among them - and still
# ended on "clean: finished".
#
# Prepended rather than replaced, so an operator who has put a different toolchain ahead
# on PATH keeps it. `command -v` downstream then answers the same question for an agent
# and for an interactive shell.
# The list covers where the targets below actually install: Homebrew, Docker Desktop and
# pipx/uv under the first three, plus Bun's own installer (`$HOME/.bun/bin`) and the official
# Go macOS package (`/usr/local/go/bin`), neither of which lands anywhere else. A default
# list that misses a tool's standard location reproduces the bug it exists to fix.
#
# Appended, never prepended. Whatever the caller put on PATH keeps priority - an operator
# with their own toolchain, and a test sandbox shimming `docker` so a suite cannot reach
# the real daemon. Prepending would silently step over both, which is the same class of
# fault as the one being fixed. Set CC_DJ_TOOL_DIRS empty to make PATH the whole answer,
# which is how a test simulates a tool that is genuinely not installed.
CC_DJ_TOOL_DIRS="${CC_DJ_TOOL_DIRS-/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.bun/bin:/usr/local/go/bin}"
if [ -n "$CC_DJ_TOOL_DIRS" ]; then
  _cc_dj_dir=""
  while IFS= read -r _cc_dj_dir; do
    [ -n "$_cc_dj_dir" ] && [ -d "$_cc_dj_dir" ] || continue
    case ":$PATH:" in
      *":$_cc_dj_dir:"*) ;;
      *) PATH="$PATH:$_cc_dj_dir" ;;
    esac
  done <<< "$(printf '%s' "$CC_DJ_TOOL_DIRS" | tr ':' '\n')"
  unset _cc_dj_dir
fi
export PATH

# Targets that ran, and targets skipped because their tool did not resolve. A clean that
# skipped most of its work ended on the same line as one that did all of it, which is how
# five dead targets survived weeks of weekly runs.
CC_DJ_RAN=0
CC_DJ_SKIPPED=0
# Reset per run alongside the other two - see `_cc_dj_clean`. Initialised only at
# load time, one failure made every later `_cc_dj_clean` in the same shell report
# FAILED>0 and return non-zero with nothing wrong, which is how a real signal turns
# into one nobody reads.

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_cc_dj_init_dirs() {
  mkdir -p "$(dirname "$CC_DJ_LOG")" || { echo "disk-janitor: cannot create log dir" >&2; return 1; }
  _cc_dj_bound_log "$CC_DJ_LOG"
  local agent
  for agent in disk-check weekly-clean; do
    _cc_dj_bound_log "$HOME/.cc-reaper/logs/launchd-$agent-stdout.log"
    _cc_dj_bound_log "$HOME/.cc-reaper/logs/launchd-$agent-stderr.log"
  done
  mkdir -p "$CC_DJ_STATE_DIR" || { echo "disk-janitor: cannot create log dir" >&2; return 1; }
}

# Bound a log to one live file plus one previous generation. cc-reaper reaps
# other tools for leaking; an unbounded log of its own is the same fault.
#
# Copy-then-truncate rather than rename: truncating keeps the inode, so a
# descriptor launchd already opened for StandardOutPath stays valid and keeps
# appending to the live file. A rename would leave launchd filling the ".old"
# copy while the live path stayed empty.
_cc_dj_bound_log() {
  local file=$1 max=${2:-1048576} size=""
  [ -f "$file" ] || return 0
  size=$(wc -c < "$file" 2>/dev/null | tr -d ' ')
  [ -n "$size" ] && [ "$size" -gt "$max" ] || return 0
  cp -f "$file" "$file.old" 2>/dev/null && : > "$file" 2>/dev/null
  return 0
}

_cc_dj_log() {
  local msg="$*"
  local ts
  ts="$(date '+%Y-%m-%dT%H:%M:%S')"
  printf "[%s] %s\n" "$ts" "$msg" | tee -a "$CC_DJ_LOG"
}

# Returns the integer free-disk percentage for the root filesystem.
_cc_dj_free_pct() {
  # macOS df -P: "Filesystem 1024-blocks Used Available Use% Mounted"
  # On modern macOS "/" is the sealed system snapshot (mostly empty — reads
  # ~93% free regardless of real usage); user data lives on
  # /System/Volumes/Data. Fall back to "/" where that mount doesn't exist.
  local vol="${CC_DJ_VOLUME:-/System/Volumes/Data}"
  [ -d "$vol" ] || vol="/"
  df -P "$vol" | awk 'NR==2 { gsub(/%/,"",$5); print 100 - $5 }'
}

# Free 1K-blocks on the same volume free_pct measures. Used to price a target from the
# delta across it: a target that freed 21 GB and one that did nothing logged the same
# "freed=?" before, and that is the distinction an operator needs.
#
# `-Pk`, not `-P`. POSIX leaves `-P` alone reporting 512-byte blocks and macOS does exactly
# that - `df -P` here prints a "512-blocks" header - so treating column 4 as KiB reported
# every saving at twice its real size. A number that is confidently wrong by 2x is worse
# than the "freed=?" it replaced, because it invites arithmetic.
_cc_dj_free_kb() {
  local vol="${CC_DJ_VOLUME:-/System/Volumes/Data}"
  [ -d "$vol" ] || vol="/"
  df -Pk "$vol" | awk 'NR==2 { print $4 }'
}

# Human-readable byte count from a 1K-block delta. Negative deltas happen - another
# process can write during a target - and are reported as 0 rather than as a negative
# saving, which would read as the target having consumed space.
_cc_dj_fmt_kb_delta() {
  local kb="$1"
  [ -n "$kb" ] || { printf '0B'; return; }
  [ "$kb" -gt 0 ] 2>/dev/null || { printf '0B'; return; }
  awk -v k="$kb" 'BEGIN{
    b=k*1024
    if (b>=1073741824) printf "%.1fG", b/1073741824
    else if (b>=1048576) printf "%.1fM", b/1048576
    else printf "%.0fK", b/1024
  }'
}

# One place that records a target as skipped, so the counter cannot drift from the log.
_cc_dj_skip() {
  CC_DJ_SKIPPED=$(( CC_DJ_SKIPPED + 1 ))
  _cc_dj_log "SKIP $*"
}

# Returns newline-separated list of TM snapshot date tokens (e.g. 2026-06-10-040000)
# Only matches com.apple.TimeMachine.<date>.local — never os.update names.
_cc_dj_tm_snapshots() {
  tmutil listlocalsnapshots / 2>/dev/null \
    | grep -E '^com\.apple\.TimeMachine\.[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}\.local$' \
    | sed 's/com\.apple\.TimeMachine\.\(.*\)\.local/\1/'
}

# Cooldown: returns 0 when notification is allowed (no state file or cooldown expired); 1 to suppress.
# $1 names the alert, so the growth watch and the free-space floor do not silence each other.
_cc_dj_cooldown_ok() {
  local state_file="$CC_DJ_STATE_DIR/cooldown-${1:-disk}"
  if [ ! -f "$state_file" ]; then
    return 0  # no prior record → allow
  fi
  local mtime now elapsed
  # mtime via stat — portable: macOS -f %m, Linux -c %Y
  mtime="$(stat -f %m "$state_file" 2>/dev/null || stat -c %Y "$state_file" 2>/dev/null || echo 0)"
  now="$(date '+%s')"
  elapsed=$(( now - mtime ))
  if [ "$elapsed" -ge "$CC_DJ_COOLDOWN_SECS" ]; then
    return 0  # cooldown expired → allow
  fi
  return 1  # within cooldown → suppress
}

_cc_dj_cooldown_touch() {
  local state_file="$CC_DJ_STATE_DIR/cooldown-${1:-disk}"
  touch "$state_file"
}

_cc_dj_notify() {
  local msg="$1"
  msg="${msg//\\/\\\\}"
  msg="${msg//\"/\\\"}"
  osascript -e "display notification \"$msg\" with title \"cc-reaper: disk-janitor\""
}

# Run "$@" for about $1 seconds. Past that it gets SIGTERM, which the worktree janitor traps
# once its current step (one removal, one du) ends, so the bound is soft by that step and
# no tree is left half removed. Returns the command's status, or 124 when it was stopped.
_cc_dj_run_bounded() {
  local secs="$1" pid waited=0; shift
  "$@" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge "$secs" ]; then
      kill -TERM "$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      return 124
    fi
    sleep 1
    waited=$((waited + 1))
  done
  wait "$pid" 2>/dev/null
}

# ---------------------------------------------------------------------------
# Deletion steps of the act that run in spot-check mode first
# ---------------------------------------------------------------------------

# A path no new deletion step may touch: anything with a homepage, uiux or
# verify-signin-redesign component, and any tree that holds, or sits under, the working
# directory of a live session with one of those names (read from the sessions' JSON).
# Prints the reason and returns 0 when protected; returns 1 when it is not. Fails closed:
# session files present but no python3 to read them protects everything.
_cc_dj_protected_tree() {
  local path="$1" lc dir="${CC_DJ_SESSIONS_DIR:-$HOME/.claude/sessions}"
  lc="/$(printf '%s' "$path" | tr 'A-Z' 'a-z')/"
  case "$lc" in
    */homepage/*|*/uiux/*|*/verify-signin-redesign*/*) echo protected-path; return 0 ;;
  esac
  [ -d "$dir" ] || return 1
  ls "$dir"/*.json >/dev/null 2>&1 || return 1
  command -v python3 >/dev/null 2>&1 || { echo protected-session; return 0; }
  python3 -I - "$dir" "$path" <<'PY' && { echo protected-session; return 0; }
import glob, json, os, sys
d, cand = sys.argv[1], os.path.realpath(sys.argv[2])
names = {"homepage", "uiux", "verify-signin-redesign"}
for f in glob.glob(os.path.join(d, "*.json")):
    try:
        s = json.load(open(f))
        name, cwd = str(s.get("name", "")).strip().lower(), s.get("cwd") or ""
    except Exception:
        continue
    if name not in names or not cwd:
        continue
    cwd = os.path.realpath(cwd)
    if cwd == cand or cwd.startswith(cand + "/") or cand.startswith(cwd + "/"):
        sys.exit(0)
sys.exit(1)
PY
  return 1
}

# Fresh holder check for one path. Sets _CC_DJ_HOLDER to none, held or unknown and
# _CC_DJ_HOLDER_SAMPLE to the first open file. Unknown (lsof cannot report, or the walk
# timed out) is never "nothing is held".
_cc_dj_path_holder() {
  local path="$1" raw rc=0 t="${CC_DJ_HOLDER_TIMEOUT_SECONDS:-120}"
  _CC_DJ_HOLDER=unknown; _CC_DJ_HOLDER_SAMPLE=""
  case "$t" in ''|*[!0-9]*|0) t=120 ;; esac
  if ! _cc_dj_lsof_usable; then _CC_DJ_HOLDER_SAMPLE="lsof cannot report open files"; return 0; fi
  raw="$(_cc_dj_run_bounded "$t" lsof -Fn +D "$path" 2>/dev/null)" || rc=$?
  if [ "$rc" -eq 124 ]; then _CC_DJ_HOLDER_SAMPLE="lsof walk timed out after ${t}s"; return 0; fi
  _CC_DJ_HOLDER_SAMPLE="$(printf '%s\n' "$raw" | sed -n 's/^n//p' | head -1)"
  if [ -n "$_CC_DJ_HOLDER_SAMPLE" ]; then _CC_DJ_HOLDER=held; else _CC_DJ_HOLDER=none; fi
}

# Node-modules template prune, a step added to the act after 2026-10-24 (stima-api#5886):
# ~/.claude/node-modules-templates held 16 GB, no schedule ran `node-modules-template.sh
# prune`, and no growth target watched it. A template is a store entry no worktree needs
# to build (apply clones it; a clone is independent), and `apply` refreshes its mtime, so
# "unused N days" is the owner's own predicate and is reproduced here exactly
# (`find -mtime -N`). The owner script has no per-path mode, so this step cannot hand it
# the paths a fresh lsof cleared; it deletes those itself and requires the script to be
# present, so a renamed or removed owner is a loud ERROR and not a deletion on a stale contract.
#
# Spot-check (default) logs each candidate - path, size, lsof result, verdict - to
# CC_DJ_SPOTCHECK_LOG under one run id and deletes nothing. Auto deletes a candidate only
# after an lsof taken immediately before shows no holder. Sets _CC_DJ_STEP_LINES for the
# act's report; returns 0 always. The daily step passes its own mode, a cap and its own days:
# with a cap, a template past the newest <cap> (by mtime, which `apply` refreshes) is a
# candidate too, unused or not.
_cc_dj_act_template_prune() {  # <step_before> [mode] [cap] [days]
  local step_before="$1" days="${4:-$CC_DJ_ACT_TEMPLATES_PRUNE_DAYS}" mode="${2:-$CC_DJ_NEW_STEPS_MODE}" cap="${3:-}"
  local script store slog runid d name bytes verdict reason why tomb
  local cand=0 removed=0 kept=0 would=0 would_bytes=0 removed_bytes=0
  _CC_DJ_STEP_LINES=""
  [ "$days" = off ] && return 0
  case "$days" in ''|*[!0-9]*|0|00*)
    _cc_dj_log "ERROR act: CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=$days is not a number of days (1 or more) or off; template prune not run"
    _CC_DJ_STEP_LINES="- ERROR: node-modules template prune not run (CC_DJ_ACT_TEMPLATES_PRUNE_DAYS=$days is not a number)"
    return 0 ;;
  esac
  days=$((10#$days))
  case "$mode" in
    spotcheck|auto) ;;
    *) _cc_dj_log "act: CC_DJ_NEW_STEPS_MODE=$mode is not spotcheck or auto; using spotcheck"; mode=spotcheck ;;
  esac
  script="${CC_DJ_ACT_TEMPLATE_SCRIPT:-$HOME/.claude/hooks/node-modules-template.sh}"
  if [ ! -x "$script" ]; then
    _cc_dj_log "ERROR act: node-modules template script $script not found or not executable; template prune not run (CC_DJ_ACT_TEMPLATE_SCRIPT overrides the path)"
    _CC_DJ_STEP_LINES="- ERROR: node-modules template prune not run (script $script not found or not executable)"
    return 0
  fi
  store="${CC_DJ_TEMPLATE_STORE:-${NODE_MODULES_TEMPLATE_STORE:-$HOME/.claude/node-modules-templates}}"
  if [ ! -d "$store" ]; then
    _CC_DJ_STEP_LINES="- node-modules template prune: no store at $store"
    return 0
  fi
  slog="${CC_DJ_SPOTCHECK_LOG:-$HOME/.cc-reaper/logs/spotcheck-disk-janitor.log}"
  mkdir -p "$(dirname "$slog")" 2>/dev/null || true
  runid="$(date -u '+%Y%m%dT%H%M%SZ')-$$"
  _cc_dj_spot() { printf '[%s] run=%s step=template-prune %s\n' "$(date '+%Y-%m-%dT%H:%M:%S')" "$runid" "$*" >> "$slog" 2>/dev/null || true; }
  _cc_dj_spot "start mode=$mode store=$store unused_days=$days${cap:+ cap=$cap}"
  # Direct children only, plain directories (a symlink is not -type d), not dot-prefixed
  # (.adopting.* is an adopt in progress).
  while IFS= read -r -d '' d; do
    name="$(basename "$d")"
    cand=$((cand + 1))
    bytes="$(_cc_dj_du_bytes "$d")"
    verdict=""; reason=""
    case "$name" in
      *[!A-Za-z0-9._-]*) verdict=keep; reason=not-a-template-key; _CC_DJ_HOLDER=skipped; _CC_DJ_HOLDER_SAMPLE="" ;;
      *) _cc_dj_path_holder "$d" ;;
    esac
    if [ -z "$verdict" ]; then
      if why="$(_cc_dj_protected_tree "$d")"; then verdict=keep; reason="$why"
      elif [ "$_CC_DJ_HOLDER" = held ]; then verdict=keep; reason=held
      elif [ "$_CC_DJ_HOLDER" = unknown ]; then verdict=keep; reason=holder-unknown
      elif [ "$mode" = spotcheck ]; then verdict=would-remove
      elif [ -d "$d" ] && [ ! -L "$d" ]; then
        # Out of apply's sight first, as the owner's own withdraw does (node-modules-template.sh
        # cmd_apply): a concurrent apply sees the template or nothing, never half of one. The
        # dot name keeps it off this list and off apply's. Then lsof again, on the renamed tree:
        # an apply that began cloning before the rename still holds it, and gets it back.
        tomb="$store/.pruning.$name.$$"
        if ! mv -- "$d" "$tomb" 2>/dev/null; then
          verdict=keep; reason=rename-failed
        else
          _cc_dj_path_holder "$tomb"
          if [ "$_CC_DJ_HOLDER" != none ]; then
            if [ ! -e "$d" ] && mv -- "$tomb" "$d" 2>/dev/null; then
              verdict=keep; reason="$_CC_DJ_HOLDER-after-rename"
            else
              verdict=keep; reason=restore-failed
              _cc_dj_log "ERROR template prune: $d was $_CC_DJ_HOLDER after its rename and could not be put back; it is at $tomb"
            fi
          else
            rm -rf -- "$tomb" 2>/dev/null
            if [ -e "$tomb" ]; then verdict=keep; reason=remove-failed; else verdict=removed; fi
          fi
        fi
      else
        verdict=keep; reason=changed-underfoot
      fi
    fi
    case "$verdict" in
      would-remove) would=$((would + 1)); would_bytes=$((would_bytes + ${bytes:-0})) ;;
      removed) removed=$((removed + 1)); removed_bytes=$((removed_bytes + ${bytes:-0})) ;;
      *) kept=$((kept + 1)) ;;
    esac
    _cc_dj_spot "mode=$mode path=$d size_bytes=${bytes:-?} holder=$_CC_DJ_HOLDER verdict=$verdict${reason:+ reason=$reason}${_CC_DJ_HOLDER_SAMPLE:+ sample=$_CC_DJ_HOLDER_SAMPLE}"
  done < <(_cc_dj_template_candidates "$store" "$days" "$cap")
  _cc_dj_spot "end mode=$mode candidates=$cand would_remove=$would removed=$removed kept=$kept"
  unset -f _cc_dj_spot
  if [ "$cand" -eq 0 ]; then
    _CC_DJ_STEP_LINES="- node-modules template prune ($mode): no template unused for ${days}+ days${cap:+ and at most $cap in the store}"
  elif [ "$mode" = spotcheck ]; then
    _CC_DJ_STEP_LINES="- node-modules template prune (spotcheck): would remove $would ($(_cc_dj_fmt_kb_delta $((would_bytes / 1024)))), kept $kept; nothing deleted; run=$runid in $slog"
  else
    _CC_DJ_STEP_LINES="- node-modules template prune (auto): removed $removed, kept $kept ($(_cc_dj_fmt_kb_delta $(( $(_cc_dj_free_kb) - step_before )))); run=$runid in $slog"
  fi
  return 0
}

# The template prune's candidates, NUL-terminated, in name order: direct children of store $1
# that are plain directories (a symlink is not -type d), not dot-prefixed (.adopting.* is an
# adopt in progress), and unused $2 days; with a cap $3, also every one past the newest $3 by
# mtime that has been unused a day or more (one applied today stays, cap or not). Ages come from
# perl's lstat, not stat(1).
_cc_dj_template_candidates() {  # <store> <days> [cap]
  if [ -z "${3:-}" ]; then
    find "$1" -mindepth 1 -maxdepth 1 -type d ! -name '.*' ! -mtime -"$2" -print0 2>/dev/null | sort -z
    return
  fi
  find "$1" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -print0 2>/dev/null |
    perl -0 -sne 'chomp; push @d, $_ if defined((lstat $_)[9]);
      END { my $now = time; my $i = 0;
            for (sort { (lstat $b)[9] <=> (lstat $a)[9] or $a cmp $b } @d) {
              my $age = $now - (lstat $_)[9];
              print "$_\0" if ($i++ >= $cap && $age >= 86400) || $age >= $days * 86400 } }' -- -days="$2" -cap="$3" |
    sort -z
}

# Daily, from --check (stima-api#7106). The act's prune runs only under CC_DJ_ACT_FREE_GB and in
# CC_DJ_NEW_STEPS_MODE, spotcheck on the host, so it never deleted: 19 templates on 2026-11-04,
# 18 of them unused 7+ days. Once a day this runs the same per-path checks with the owner's
# `prune 7` predicate and a cap of CC_DJ_TEMPLATE_CAP templates, least recently used first.
# A held, unknown or protected template is kept; the daily stamp is written only after it ran.
_cc_dj_template_prune_daily() {
  local stamp="${CC_DJ_STATE_DIR%/}/template-prune-daily.stamp" mode="$CC_DJ_TEMPLATE_DAILY" store cap="$CC_DJ_TEMPLATE_CAP"
  [ "$mode" = off ] && return 0
  case "$mode" in
    auto|spotcheck) ;;
    *) _cc_dj_log "daily template prune: CC_DJ_TEMPLATE_DAILY=$mode is not auto, spotcheck or off; using spotcheck"; mode=spotcheck ;;
  esac
  case "$cap" in
    ''|*[!0-9]*|0|00*) _cc_dj_log "ERROR daily template prune: CC_DJ_TEMPLATE_CAP=$cap is not a whole number of templates (1 or more); not run"; return 0 ;;
  esac
  store="${CC_DJ_TEMPLATE_STORE:-${NODE_MODULES_TEMPLATE_STORE:-$HOME/.claude/node-modules-templates}}"
  [ -d "$store" ] || return 0
  if [ -f "$stamp" ] && [ $(( $(date +%s) - $(stat -f %m "$stamp" 2>/dev/null || stat -c %Y "$stamp") )) -lt 86400 ]; then
    return 0
  fi
  _cc_dj_act_template_prune "$(_cc_dj_free_kb)" "$mode" "$((10#$cap))" "$CC_DJ_TEMPLATE_DAILY_DAYS"
  [ -z "$_CC_DJ_STEP_LINES" ] || _cc_dj_log "daily template prune: ${_CC_DJ_STEP_LINES#- }"
  touch "$stamp"
}

# A non-negative decimal number of GB as whole KiB. Status 1 for anything else.
_cc_dj_gb_to_kb() {
  case "$1" in ''|*[!0-9.]*|.|*.*.*) return 1 ;; esac
  awk -v g="$1" 'BEGIN { printf "%d", g * 1048576 }'
}

# Open files under a directory, for the go build cache step: ONE system-wide `lsof -nP -Fn`
# right before a delete, filtered by prefix, never a per-file lsof over ~100k entries. Writes the
# held paths (spelled under $1) to $2 and returns 0 when the listing is usable. An lsof that
# cannot report (missing, it timed out after CC_DJ_HOLDER_TIMEOUT_SECONDS, it exited non-zero, it
# cannot even see this shell's working directory, or lists no path) returns 1: unknown is held,
# and the caller deletes nothing.
_cc_dj_go_build_held() {  # <dir> <outfile>
  local dir="$1" out="$2" snap real rc=0 t="${CC_DJ_HOLDER_TIMEOUT_SECONDS:-120}"
  case "$t" in ''|*[!0-9]*|0) t=120 ;; esac
  _cc_dj_lsof_usable || return 1
  snap="$(mktemp "${TMPDIR:-/tmp}/go-build-lsof.XXXXXX")" || return 1
  # Bounded, and with -b (no kernel call that can block): on a dead network mount an unbounded
  # system-wide lsof hangs the whole --check and the growth-watch alert after it. A timeout, or
  # any non-zero exit even with part of a listing, is not a listing: unknown is held.
  _cc_dj_run_bounded "$t" lsof -nP -b -Fn > "$snap" 2>/dev/null || rc=$?
  if [ "$rc" -ne 0 ]; then rm -f "$snap"; return 1; fi
  if ! grep -q '^n/' "$snap"; then rm -f "$snap"; return 1; fi
  real="$(cd "$dir" 2>/dev/null && pwd -P)" || real="$dir"
  awk -v a="$dir/" -v b="$real/" '
    /^n/ { n = substr($0, 2)
           if (index(n, a) == 1) print n
           else if (index(n, b) == 1) print a substr(n, length(b) + 1) }' "$snap" > "$out"
  rm -f "$snap"
  return 0
}

# How many listed entries (the NUL-separated lists after $1) are in the held set ($1, one path per
# line). A held path holds its ancestors too, so an entry directory is held when anything inside it is:
# a running `go run` executable is open as <cache>/<xx>/<hash>-d/<name>.
_cc_dj_go_build_count_held() {  # <held> <list>...
  [ -s "$1" ] || { printf 0; return; }
  perl -e 'open(H, "<", shift @ARGV) or exit 2; my %h;
           while (<H>) { chomp; $h{$_} = 1; my $q = $_; while ($q =~ s{/[^/]+$}{}) { $h{$q} = 1 } } close H;
           $/ = "\0"; my $n = 0;
           for my $lf (@ARGV) { open(L, "<", $lf) or exit 2; while (my $f = <L>) { chomp $f; $n++ if $h{$f} } close L }
           print $n' "$@" 2>/dev/null || printf unknown
}
# The listed entries ($2) that are not in the held set ($1), NUL-separated, in order. Nonzero when
# it could not be built, and the caller then deletes nothing.
_cc_dj_go_build_unheld() {  # <held> <list>
  perl -e 'open(H, "<", $ARGV[0]) or exit 2; my %h;
           while (<H>) { chomp; $h{$_} = 1; my $q = $_; while ($q =~ s{/[^/]+$}{}) { $h{$q} = 1 } } close H;
           $/ = "\0"; open(L, "<", $ARGV[1]) or exit 2;
           while (my $f = <L>) { chomp $f; print $f, "\0" unless $h{$f} } close STDOUT or exit 3' "$1" "$2"
}

# The `<hash>-d` DIRECTORIES one level under the two-hex-digit subdirectories, NUL-separated: since
# go1.24 `go run` and `go tool` cache their executable as <xx>/<hash>-d/<name>, 19.6 of the 26.7 GiB of
# the live cache on 2026-11-13, and the regular-file selectors never saw them (stima-api#8198). One is
# listed only when it is older than <age> minutes AND so is everything inside it: its age is its newest
# member's. It is removed whole. find does not follow symlinks, so a symlinked entry is not a directory
# here. A find that fails part-way is a non-zero status, and the caller deletes nothing from the list.
_cc_dj_go_cache_dirs() {  # <cache> <age minutes>
  (
    set -o pipefail
    local inside
    find "$1" -mindepth 2 -maxdepth 2 -path "$1/[0-9a-f][0-9a-f]/*-d" -type d -mmin +"$2" -print0 2>/dev/null |
    while IFS= read -r -d '' d; do
      # Only an inner find that exits 0 with no output makes a directory stale: one that fails
      # (unreadable, vanished) keeps it, and this status is the outer find's alone.
      if inside="$(find "$d" ! -mmin +"$2" -print -quit 2>/dev/null)" && [ -z "$inside" ]; then
        printf '%s\0' "$d"
      fi
    done
  )
}

# Go build cache age trim (rule go-build-age), a step added to the act after 2026-10-24
# (stima-api#5886). It runs when any of three triggers holds, and deletes entries unused for
# CC_DJ_GO_BUILD_MAX_AGE_MIN minutes:
#   low-free   free space under CC_DJ_ACT_LOW_FREE_GB (the CI heavy-slot floor), where the skills
#              hook's pressure trim above has not freed enough;
#   soft-free  free space under CC_DJ_GO_BUILD_FREE_GB (default 35), the earlier floor;
#   over-cap   the cache itself over CC_DJ_GO_BUILD_CAP_GB (default 8), measured with one bounded
#              `du -sk`, whatever the free space.
# The last two also run from --check outside the act (_cc_dj_go_build_guard), so the cache is held
# down without reclaim-byproducts.sh, which was its only trimmer and hung for hours on 2026-10-24.
#
# mtime is the LRU signal: Go refreshes an entry's mtime each time a build uses it, at most once
# an hour (cmd/go/internal/cache, mtimeInterval), and its own trim deletes by the same mtime after
# five days. So an entry used within the last hour is always younger than 120 minutes, and an
# age under 60 minutes is refused: a hot entry could look unused.
#
# No per-file lsof, unlike the template prune: Go treats a missing, truncated or mismatched entry
# as a cache miss and rebuilds it, a build that already opened a file keeps reading it after the
# unlink, and an entry being written right now is minutes old, never a candidate. Per-file lsof
# over ~100k entries would also cost more than the step frees time for. What it does instead is ONE
# system-wide lsof listing taken right before the delete: an entry any process holds open is taken
# off the list, and an lsof that cannot report deletes nothing (verdict=nothing-deleted
# reason=lsof-unusable). Only regular files one
# level under the two-hex-digit subdirectories and the `<hash>-d` directories there
# (_cc_dj_go_cache_dirs): never README, trim.txt or other top-level files
# (an old testexpire.txt deleted would make expired test results valid again), never another
# directory, never through a symlink (find does not follow them, and a symlinked cache root
# is refused).
#
# One find pass lists the candidates, one stat pass sums their sizes; auto then removes exactly
# that list. The step shares a bound of a third of CC_DJ_ACT_TRIM_SECONDS across the three, and a
# listing the bound cut short deletes nothing. Spot-check (default) logs count, bytes, run id,
# rule and a three-path sample to CC_DJ_SPOTCHECK_LOG and deletes nothing. Sets
# _CC_DJ_STEP_LINES; returns 0 always.
_cc_dj_act_go_build_age() {
  local step_before="$1" age="$CC_DJ_GO_BUILD_MAX_AGE_MIN" mode="$CC_DJ_NEW_STEPS_MODE"
  local low_gb dir why slog runid list sizes bound deadline left rc count bytes sample label
  local trigger soft_kb cap_kb cache_kb="" du_out mbound held held_n=0 keep kept_n dlist dkeep dcount dbytes
  _CC_DJ_STEP_LINES=""
  label="go build cache age trim"
  [ "$age" = off ] && return 0
  case "$age" in ''|*[!0-9]*)
    _cc_dj_log "ERROR act: CC_DJ_GO_BUILD_MAX_AGE_MIN=$age is not a number of minutes (60 or more) or off; $label not run"
    _CC_DJ_STEP_LINES="- ERROR: $label not run (CC_DJ_GO_BUILD_MAX_AGE_MIN=$age is not a number)"
    return 0 ;;
  esac
  age=$((10#$age))
  if [ "$age" -lt 60 ]; then
    _cc_dj_log "ERROR act: CC_DJ_GO_BUILD_MAX_AGE_MIN=$age is under 60; Go refreshes a used entry's mtime only hourly; $label not run"
    _CC_DJ_STEP_LINES="- ERROR: $label not run (CC_DJ_GO_BUILD_MAX_AGE_MIN=$age is under 60)"
    return 0
  fi
  # The caller validated CC_DJ_ACT_LOW_FREE_GB and CC_DJ_ACT_TRIM_SECONDS before calling.
  low_gb=$((10#$CC_DJ_ACT_LOW_FREE_GB))
  case "$step_before" in ''|*[!0-9]*) _CC_DJ_STEP_LINES="- $label: free space unreadable; not run"; return 0 ;; esac
  case "$mode" in
    spotcheck|auto) ;;
    *) _cc_dj_log "act: CC_DJ_NEW_STEPS_MODE=$mode is not spotcheck or auto; using spotcheck"; mode=spotcheck ;;
  esac
  dir="${CC_DJ_GO_BUILD_DIR:-}"
  if [ -z "$dir" ]; then
    if ! command -v go >/dev/null 2>&1; then
      _CC_DJ_STEP_LINES="- $label: not run (go not found; CC_DJ_GO_BUILD_DIR names the cache)"
      return 0
    fi
    dir="$(go env GOCACHE 2>/dev/null)"
  fi
  dir="${dir%/}"
  # An absolute, plain directory, and no glob characters: the find below matches by -path.
  case "$dir" in
    /*) ;;
    *) _CC_DJ_STEP_LINES="- $label: not run (cache '$dir' is not an absolute path)"; return 0 ;;
  esac
  case "$dir" in *[*?[\\]*)
    _CC_DJ_STEP_LINES="- $label: not run (cache path $dir has glob characters)"; return 0 ;;
  esac
  if [ -L "$dir" ] || [ ! -d "$dir" ]; then
    _CC_DJ_STEP_LINES="- $label: not run ($dir is not a directory, or is a symlink)"
    return 0
  fi
  if why="$(_cc_dj_protected_tree "$dir")"; then
    _CC_DJ_STEP_LINES="- $label: not run ($dir is protected: $why)"
    return 0
  fi
  bound=$(( 10#$CC_DJ_ACT_TRIM_SECONDS / 3 )); [ "$bound" -ge 1 ] || bound=1
  # Why it runs. Free space first (no measuring), the cache's own size last (one bounded du).
  trigger=""
  if [ "$step_before" -lt $(( low_gb * 1048576 )) ]; then
    trigger="low-free"
  else
    if [ "$CC_DJ_GO_BUILD_FREE_GB" != off ]; then
      if soft_kb="$(_cc_dj_gb_to_kb "$CC_DJ_GO_BUILD_FREE_GB")"; then
        [ "$step_before" -lt "$soft_kb" ] && trigger="soft-free"
      else
        _cc_dj_log "ERROR act: CC_DJ_GO_BUILD_FREE_GB=$CC_DJ_GO_BUILD_FREE_GB is not a number of GB or off; the soft free-space trigger is off"
      fi
    fi
    if [ -z "$trigger" ] && [ "$CC_DJ_GO_BUILD_CAP_GB" != off ]; then
      if cap_kb="$(_cc_dj_gb_to_kb "$CC_DJ_GO_BUILD_CAP_GB")"; then
        du_out="$CC_DJ_STATE_DIR/go-build-age.$$.du"
        mbound=$bound; [ "$mbound" -le 120 ] || mbound=120
        rc=0
        _cc_dj_run_bounded "$mbound" /bin/sh -c 'exec /usr/bin/du -sk "$1" > "$2" 2>/dev/null' _ "$dir" "$du_out" || rc=$?
        cache_kb="$(awk 'NR == 1 && $1 ~ /^[0-9]+$/ { print $1 }' "$du_out" 2>/dev/null)"
        rm -f "$du_out"
        if [ "$rc" -eq 124 ] || [ -z "$cache_kb" ]; then
          # Unmeasured is not over the cap: the free-space triggers still stand, and nothing is
          # deleted on a guess. Said in the log so a cache nobody could measure is not silent.
          _cc_dj_log "act: go build cache $dir could not be measured within ${mbound}s (rc=$rc); the cap trigger did not run"
          cache_kb=""
        elif [ "$cache_kb" -ge "$cap_kb" ]; then
          trigger="over-cap"
        fi
      else
        _cc_dj_log "ERROR act: CC_DJ_GO_BUILD_CAP_GB=$CC_DJ_GO_BUILD_CAP_GB is not a number of GB or off; the size cap trigger is off"
      fi
    fi
  fi
  if [ -z "$trigger" ]; then
    _CC_DJ_STEP_LINES="- $label: not run, free $(_cc_dj_fmt_kb_delta "$step_before") is not under ${low_gb} GB (soft floor ${CC_DJ_GO_BUILD_FREE_GB}) and the cache is $([ -n "$cache_kb" ] && _cc_dj_fmt_kb_delta "$cache_kb" || printf 'not measured'), not over the ${CC_DJ_GO_BUILD_CAP_GB} GB cap"
    return 0
  fi
  slog="${CC_DJ_SPOTCHECK_LOG:-$HOME/.cc-reaper/logs/spotcheck-disk-janitor.log}"
  mkdir -p "$(dirname "$slog")" 2>/dev/null || true
  runid="$(date -u '+%Y%m%dT%H%M%SZ')-$$"
  _cc_dj_spot() { printf '[%s] run=%s step=go-build-age %s\n' "$(date '+%Y-%m-%dT%H:%M:%S')" "$runid" "$*" >> "$slog" 2>/dev/null || true; }
  _cc_dj_spot "start mode=$mode rule=go-build-age dir=$dir max_age_min=$age trigger=$trigger${cache_kb:+ cache_kb=$cache_kb}"
  list="$CC_DJ_STATE_DIR/go-build-age.$$.list"; sizes="$CC_DJ_STATE_DIR/go-build-age.$$.sizes"
  dlist="$CC_DJ_STATE_DIR/go-build-age.$$.dlist"; dkeep="$CC_DJ_STATE_DIR/go-build-age.$$.dkeep"
  deadline=$(( $(date +%s) + bound ))
  # find does not follow symlinks (-P is its default): a symlinked hex directory is not
  # descended, and a symlinked entry is not -type f.
  rc=0
  _cc_dj_run_bounded "$bound" find "$dir" -mindepth 2 -maxdepth 2 -path "$dir/[0-9a-f][0-9a-f]/*" \
    -type f ! -name README ! -name trim.txt -mmin +"$age" -print0 > "$list" 2>/dev/null || rc=$?
  : > "$dlist"
  if [ "$rc" -eq 0 ]; then
    left=$(( deadline - $(date +%s) )); [ "$left" -ge 1 ] || left=1
    _cc_dj_run_bounded "$left" _cc_dj_go_cache_dirs "$dir" "$age" > "$dlist" 2>/dev/null || rc=$?
  fi
  count="$(cat "$list" "$dlist" 2>/dev/null | tr -cd '\000' | wc -c | tr -d ' ')"; count="${count:-0}"
  if [ "$rc" -ne 0 ]; then
    # 124 is the bound; anything else is find failing part-way. Either way the list may be
    # cut mid-path, so nothing is deleted from it.
    _cc_dj_spot "end mode=$mode rule=go-build-age listing=incomplete rc=$rc partial_count=$count verdict=nothing-deleted"
    unset -f _cc_dj_spot; rm -f "$list" "$sizes" "$dlist"
    _CC_DJ_STEP_LINES="- $label ($mode): listing $dir did not finish (rc=$rc, bound ${bound}s); nothing deleted; run=$runid in $slog"
    return 0
  fi
  bytes=0; sample=""
  if [ "$count" -gt 0 ]; then
    left=$(( deadline - $(date +%s) )); [ "$left" -ge 1 ] || left=1
    # stat by absolute path: a PATH stat is not guaranteed to be the BSD one. xargs reads the
    # list through sh, because a background job's own stdin is /dev/null.
    rc=0
    _cc_dj_run_bounded "$left" /bin/sh -c 'exec xargs -0 /usr/bin/stat -f %z < "$1"' _ "$list" > "$sizes" 2>/dev/null || rc=$?
    bytes="$(awk '{ s += $1 } END { printf "%d", s }' "$sizes" 2>/dev/null)"; bytes="${bytes:-0}"
    # A directory entry weighs what `du` says of it, as one unit.
    if [ -s "$dlist" ]; then
      left=$(( deadline - $(date +%s) )); [ "$left" -ge 1 ] || left=1
      _cc_dj_run_bounded "$left" /bin/sh -c 'exec xargs -0 /usr/bin/du -sk < "$1"' _ "$dlist" > "$sizes" 2>/dev/null || rc=$?
      dbytes="$(awk '{ s += $1 * 1024 } END { printf "%d", s }' "$sizes" 2>/dev/null)"
      bytes=$(( bytes + ${dbytes:-0} ))
    fi
    [ "$rc" -eq 0 ] || bytes="${bytes}+"
    sample="$(cat "$list" "$dlist" | tr '\000' '\n' | head -3 | tr '\n' ' ')"; sample="${sample% }"
  fi
  if [ "$count" -eq 0 ]; then
    _cc_dj_spot "end mode=$mode rule=go-build-age count=0 bytes=0 verdict=none"
    _CC_DJ_STEP_LINES="- $label ($mode): no entry in $dir unused for ${age}+ min"
  elif [ "$mode" = spotcheck ]; then
    # What an auto run would skip: the entries a process holds open right now, from one lsof.
    held="$CC_DJ_STATE_DIR/go-build-age.$$.held"
    if _cc_dj_go_build_held "$dir" "$held"; then held_n="$(_cc_dj_go_build_count_held "$held" "$list" "$dlist")"; else held_n="unknown"; fi
    rm -f "$held"
    _cc_dj_spot "end mode=spotcheck rule=go-build-age count=$count bytes=$bytes verdict=would-remove decision=would-remove trigger=$trigger held=$held_n sample=$sample"
    _CC_DJ_STEP_LINES="- $label (spotcheck, rule go-build-age): would remove $count entries ($bytes bytes) unused ${age}+ min in $dir; trigger $trigger; nothing deleted; run=$runid in $slog"
  else
    left=$(( deadline - $(date +%s) ))
    if [ "$left" -lt 1 ]; then
      _cc_dj_spot "end mode=auto rule=go-build-age count=$count bytes=$bytes verdict=nothing-deleted reason=budget-spent trigger=$trigger"
      _CC_DJ_STEP_LINES="- $label (auto): the ${bound}s bound was spent listing $count entries; nothing deleted; run=$runid in $slog"
    else
      # The listing may be minutes old and the lsof is taken now: an entry a process holds open
      # is taken off the list, and an lsof that cannot report deletes nothing.
      held="$CC_DJ_STATE_DIR/go-build-age.$$.held"; keep="$CC_DJ_STATE_DIR/go-build-age.$$.keep"
      if ! _cc_dj_go_build_held "$dir" "$held"; then
        rm -f "$held" "$keep" "$dkeep"
        _cc_dj_spot "end mode=auto rule=go-build-age count=$count bytes=$bytes verdict=nothing-deleted reason=lsof-unusable trigger=$trigger"
        _CC_DJ_STEP_LINES="- $label (auto): lsof cannot report open files, so holders cannot be ruled out; nothing deleted; run=$runid in $slog"
        unset -f _cc_dj_spot; rm -f "$list" "$sizes" "$dlist"
        return 0
      fi
      held_n="$(_cc_dj_go_build_count_held "$held" "$list" "$dlist")"
      _cc_dj_go_build_unheld "$held" "$list" > "$keep" 2>/dev/null || { : > "$keep"; held_n="unknown"; }
      _cc_dj_go_build_unheld "$held" "$dlist" > "$dkeep" 2>/dev/null || { : > "$dkeep"; held_n="unknown"; }
      kept_n="$(cat "$keep" "$dkeep" 2>/dev/null | tr -cd '\000' | wc -c | tr -d ' ')"; kept_n="${kept_n:-0}"
      # Files: rm -f without -r, so a path that became a directory since the listing is left, and
      # a path that became a symlink loses the link, never its target. The `<hash>-d` directories
      # are what the listing named, removed whole; a symlink that replaced one loses only itself.
      rc=0
      if [ -s "$keep" ]; then
        _cc_dj_run_bounded "$left" /bin/sh -c 'exec xargs -0 rm -f -- < "$1"' _ "$keep" >/dev/null 2>&1 || rc=$?
      fi
      if [ -s "$dkeep" ]; then
        left=$(( deadline - $(date +%s) )); [ "$left" -ge 1 ] || left=1
        _cc_dj_run_bounded "$left" /bin/sh -c 'exec xargs -0 rm -rf -- < "$1"' _ "$dkeep" >/dev/null 2>&1 || rc=$?
      fi
      _cc_dj_spot "end mode=auto rule=go-build-age count=$count bytes=$bytes rc=$rc verdict=removed trigger=$trigger removed=$kept_n held=$held_n sample=$sample"
      _CC_DJ_STEP_LINES="- $label (auto, rule go-build-age): removed $count entries ($bytes bytes listed) unused ${age}+ min in $dir; trigger $trigger (rc=$rc; $(_cc_dj_fmt_kb_delta $(( $(_cc_dj_free_kb) - step_before ))) freed)$([ "$held_n" != 0 ] && printf '; %s held open and kept' "$held_n"); run=$runid in $slog"
      rm -f "$held" "$keep" "$dkeep"
    fi
  fi
  unset -f _cc_dj_spot; rm -f "$list" "$sizes" "$dlist"
  return 0
}

# Below CC_DJ_ACT_FREE_GB free, act instead of only notifying. On 2026-10-04 --check logged
# BELOW threshold every hour from 10% free, sent one desktop notification nobody saw and
# reclaimed nothing; at 20 GB the CI slots declined jobs and merge-gate queued for 90
# minutes (stima-api#3337). GB, not %, because the floor that matters is the CI's 20 GB.
#
# Each step is the owner's own reclaimer, bounded and safe beside running work: the skills
# hook's pressure trim of the go cache (idle entries first, never a clear for pressure); the go
# build cache age trim (go-build-age) and, always, the node-modules template prune, both gated by
# CC_DJ_NEW_STEPS_MODE. The act itself runs only below CC_DJ_ACT_FREE_GB (30), which is under the
# step's soft floor (CC_DJ_GO_BUILD_FREE_GB, 35), so the step's effective free-space trigger inside
# the act is that 30 GB, not CC_DJ_ACT_LOW_FREE_GB (20), which only picks the label and the shorter
# cooldown; then the worktree janitor's regenerable trim (unheld, unclaimed trees only; trees and branches
# stay). Chrome clones and host temp already ran above. One run at a time (a lock), and
# at most one per CC_DJ_ACT_COOLDOWN_SECS, so hourly checks do not stack. The record goes
# to CC_DJ_ALERT_ISSUE, where a person reads it; the desktop notification stays as well.
_cc_dj_low_disk_act() {
  local free_kb="$1" lock="$CC_DJ_STATE_DIR/low-disk-act.lock" before after step_before rc body hook janitor
  local v floor_gb trim_s cool_s budget low_gb low_cool_s
  [ "$CC_DJ_ACT_FREE_GB" = off ] && return 0
  # A bad value logs and skips the action; it never aborts the rest of the hourly check.
  for v in CC_DJ_ACT_FREE_GB CC_DJ_ACT_TRIM_SECONDS CC_DJ_ACT_COOLDOWN_SECS CC_DJ_ACT_LOW_FREE_GB CC_DJ_ACT_LOW_COOLDOWN_SECS; do
    case "${!v}" in ''|*[!0-9]*) _cc_dj_log "act: $v=${!v} is not a number; not acting"; return 0 ;; esac
  done
  case "$free_kb" in ''|*[!0-9]*) _cc_dj_log "act: free space unreadable; not acting"; return 0 ;; esac
  # 10# so 08 is eight, not an octal error.
  floor_gb=$((10#$CC_DJ_ACT_FREE_GB)); trim_s=$((10#$CC_DJ_ACT_TRIM_SECONDS)); cool_s=$((10#$CC_DJ_ACT_COOLDOWN_SECS))
  [ "$free_kb" -lt $(( floor_gb * 1048576 )) ] || return 0
  # Under the CI heavy-slot floor the shorter cooldown applies; it never lengthens an
  # ordinary one an operator already set shorter.
  low_gb=$((10#$CC_DJ_ACT_LOW_FREE_GB)); low_cool_s=$((10#$CC_DJ_ACT_LOW_COOLDOWN_SECS))
  if [ "$free_kb" -lt $(( low_gb * 1048576 )) ] && [ "$low_cool_s" -lt "$cool_s" ]; then cool_s=$low_cool_s; fi
  if ! CC_DJ_COOLDOWN_SECS="$cool_s" _cc_dj_cooldown_ok act; then
    _cc_dj_log "act: free $(_cc_dj_fmt_kb_delta "$free_kb") < ${floor_gb}GB, but acted within ${cool_s}s; not again"
    return 0
  fi
  # A lock older than twice the trim bound belongs to a run that was killed.
  if [ -d "$lock" ] && [ $(( $(date +%s) - $(/usr/bin/stat -f %m "$lock" 2>/dev/null || /usr/bin/stat -c %Y "$lock" 2>/dev/null || date +%s) )) -gt $(( 2 * trim_s + 600 )) ]; then
    rmdir "$lock" 2>/dev/null && _cc_dj_log "act: removed a stale lock $lock"
  fi
  if ! mkdir "$lock" 2>/dev/null; then
    _cc_dj_log "act: another low-disk action holds $lock; not acting"
    return 0
  fi
  _cc_dj_cooldown_touch act
  before="$free_kb"
  body="cc-reaper disk-janitor acted: free $(_cc_dj_fmt_kb_delta "$before") < ${floor_gb} GB on $(hostname -s) at $(date '+%Y-%m-%dT%H:%M:%S%z')."

  # The installed copy: install.sh deploys the scripts to ~/.cc-reaper, as resource-watch.sh
  # expects. This default pointed at ~/.claude/hooks/, where the file never was, so on
  # 2026-10-18 and 2026-10-24 the go cache trim was "skipped" every time (stima-api#5886).
  hook="${CC_DJ_ACT_GO_CACHE_HOOK:-$HOME/.cc-reaper/reclaim-byproducts.sh}"
  step_before="$(_cc_dj_free_kb)"
  if [ -x "$hook" ]; then
    rc=0; "$hook" --go-cache >/dev/null 2>&1 || rc=$?
    body="$body"$'\n'"- go cache pressure trim (rc=$rc): $(_cc_dj_fmt_kb_delta $(( $(_cc_dj_free_kb) - step_before )))"
  else
    # An ERROR, not a quiet skip: the body goes to the alert comment, which is what an
    # operator reads, and the line is greppable in the log.
    _cc_dj_log "ERROR act: go cache hook $hook not found or not executable; the go build cache was not trimmed (CC_DJ_ACT_GO_CACHE_HOOK overrides the path)"
    body="$body"$'\n'"- ERROR: go cache pressure trim not run (hook $hook not found or not executable)"
  fi

  step_before="$(_cc_dj_free_kb)"
  _CC_DJ_GO_BUILD_RAN=1
  _cc_dj_act_go_build_age "$step_before"
  [ -z "$_CC_DJ_STEP_LINES" ] || body="$body"$'\n'"$_CC_DJ_STEP_LINES"

  step_before="$(_cc_dj_free_kb)"
  _cc_dj_act_template_prune "$step_before"
  [ -z "$_CC_DJ_STEP_LINES" ] || body="$body"$'\n'"$_CC_DJ_STEP_LINES"

  janitor="${CC_DJ_ACT_WORKTREE_JANITOR:-$HOME/.cc-reaper/worktree-janitor.sh}"
  step_before="$(_cc_dj_free_kb)"
  if [ "$CC_DJ_TRIM_WORKTREES" = 1 ] && [ -x "$janitor" ]; then
    # The janitor yields by its own sweep budget at half the bound, so it writes its cursors
    # and releases its lock; the kill at the bound then only catches one worktree that hung.
    # A TERM loses the repository cursor, and every act would restart in the same repository.
    # The janitor reads 0 as unbounded, so neither the halved bound nor a caller's 0 may pass one.
    budget=$(( trim_s / 2 )); [ "$budget" -ge 1 ] || budget=1
    case "${CC_WJ_SWEEP_BUDGET_SECONDS:-}" in
      ''|*[!0-9]*|0|00*) ;;
      *) [ "$((10#$CC_WJ_SWEEP_BUDGET_SECONDS))" -lt "$budget" ] && budget=$((10#$CC_WJ_SWEEP_BUDGET_SECONDS)) ;;
    esac
    rc=0; _cc_dj_run_bounded "$trim_s" env CC_WJ_SWEEP_BUDGET_SECONDS="$budget" "$janitor" --trim-regenerable --apply >/dev/null 2>&1 || rc=$?
    case "$rc" in 0) rc=done ;; 124) rc="stopped after ${trim_s}s" ;; *) rc="rc=$rc" ;; esac
    body="$body"$'\n'"- worktree regenerable trim ($rc): $(_cc_dj_fmt_kb_delta $(( $(_cc_dj_free_kb) - step_before )))"
  else
    body="$body"$'\n'"- worktree regenerable trim: skipped (enabled=$CC_DJ_TRIM_WORKTREES)"
  fi

  after="$(_cc_dj_free_kb)"
  body="$body"$'\n'"Free after: $(_cc_dj_fmt_kb_delta "$after")."
  rc="$(grep 'growth: top ' "$CC_DJ_LOG" 2>/dev/null | tail -1 | sed 's/^.*growth: top //')"
  [ -z "$rc" ] || body="$body"$'\n'"Top growers (last growth watch): $rc"
  rmdir "$lock" 2>/dev/null
  while IFS= read -r rc; do _cc_dj_log "act: $rc"; done <<< "$body"

  _cc_dj_alert act "$body"
}

# The go build cache guard, from --check, independent of the low-disk act and of
# reclaim-byproducts.sh (stima-api#5886): the cache over its size ceiling, or free space under the
# soft floor, runs the same go-build-age step the act runs (spot-check by default: it logs
# decision=would-remove and deletes nothing). Skipped when the act already ran the step in this
# check, when CC_DJ_ACT_FREE_GB=off (the operator's switch for every action), and when both new
# triggers are off. Log only: the act's alert comment is not posted for it.
_CC_DJ_GO_BUILD_RAN=0
_cc_dj_go_build_guard() {
  local v line
  [ "$_CC_DJ_GO_BUILD_RAN" = 1 ] && return 0
  [ "$CC_DJ_ACT_FREE_GB" = off ] && return 0
  [ "$CC_DJ_GO_BUILD_CAP_GB" = off ] && [ "$CC_DJ_GO_BUILD_FREE_GB" = off ] && return 0
  for v in CC_DJ_ACT_LOW_FREE_GB CC_DJ_ACT_TRIM_SECONDS; do
    case "${!v}" in ''|*[!0-9]*) _cc_dj_log "go-build guard: $v=${!v} is not a number; not run"; return 0 ;; esac
  done
  _CC_DJ_GO_BUILD_RAN=1
  _cc_dj_act_go_build_age "$(_cc_dj_free_kb)"
  while IFS= read -r line; do
    [ -z "$line" ] || _cc_dj_log "go-build guard: ${line#- }"
  done <<< "$_CC_DJ_STEP_LINES"
  return 0
}

# Comment $2 on CC_DJ_ALERT_ISSUE (owner/repo#N) when it is set; $1 prefixes the log lines.
_cc_dj_alert() {
  local tag="$1" body="$2"
  [ -n "$CC_DJ_ALERT_ISSUE" ] || return 0
  case "$CC_DJ_ALERT_ISSUE" in
    */*'#'[0-9]*)
      if command -v gh >/dev/null 2>&1 &&
         printf '%s\n' "$body" | gh issue comment "${CC_DJ_ALERT_ISSUE##*#}" --repo "${CC_DJ_ALERT_ISSUE%%#*}" --body-file - >/dev/null 2>&1; then
        _cc_dj_log "$tag: commented on $CC_DJ_ALERT_ISSUE"
      else
        _cc_dj_log "$tag: could not comment on $CC_DJ_ALERT_ISSUE"
      fi ;;
    *) _cc_dj_log "$tag: CC_DJ_ALERT_ISSUE=$CC_DJ_ALERT_ISSUE is not owner/repo#N; not commented" ;;
  esac
}

# ---------------------------------------------------------------------------
# Host retention (stima-api#7881): age-expired or regenerable artifacts of our own tooling
# ---------------------------------------------------------------------------
#
# Eight rules; all but subagent-transcripts have a mode knob (CC_DJ_RET_<RULE>_MODE: apply, shadow or off;
# anything else reads as shadow); subagent-transcripts always applies, and its dry run is
# `--retention-report`. One report line each, giving bytes. Shadow lists what apply would remove (item
# lines to CC_DJ_SPOTCHECK_LOG) and removes nothing. `--retention-report` forces every rule to
# shadow for one run. Run from --check each hour, and by hand.
#
#   gcloud-logs      files under ~/.config/gcloud/logs older than CC_DJ_RET_GCLOUD_DAYS (14)
#   release-owner    run dirs under ~/.claude/jobs/release-owner past the newest CC_DJ_RET_RELEASE_KEEP
#                    (5), never one with a file modified in CC_DJ_RET_RELEASE_RECENT_HOURS (24)
#   scratchpads      <CC_DJ_RET_SCRATCH_ROOT>/*/<session-uuid>, nothing in it modified for
#                    CC_DJ_RET_SCRATCH_DAYS (3) and no live session, holder or protected name
#   projects         ~/.claude/projects/<encoded worktree path> whose worktree directory is gone and
#                    that nothing under has changed for CC_DJ_RET_PROJECTS_DAYS (7)
#   subagent-transcripts  <projects>/<project>/<session id>/subagents/* older than the cleanupPeriodDays of
#                    ~/.claude/settings.json (absent or not a whole number of days: nothing) whose parent
#                    session has a name that is not AnyFast, infra, anyfast-pricing or relay-sop-N (a name
#                    nothing establishes keeps), held by no process (stima-api#12756)
#   go-cache         `go clean -cache` when free space is under CC_DJ_RET_GOCACHE_ACT_GB (default
#                    CC_RW_DISK_ACT_GB, 40) and no run in CC_DJ_RET_GOCACHE_INTERVAL_SECONDS (86400)
#   evidence         ~/handoffs/i<N>* quiet for CC_DJ_RET_EVIDENCE_DAYS (7) and ~/.codex/helmway-evidence/*
#                    (no age: CC_DJ_RET_CODEX_DAYS, 0), whose every named issue is CLOSED (one gh read per
#                    run); ~/.codex/worktrees/* clean with every commit on a remote; ~/.codex/archived_sessions/*
#                    (never an sqlite file); the last two only when no process holds anything in them.
#                    Nothing else under ~/.codex is a root: auth.json, config.toml, packages, plugins, sessions.
#   dev-processes    next dev / proxy.mjs / ... running CC_DJ_RET_DEV_MIN_AGE_HOURS (168)+ in a merged
#                    or idle worktree whose Claude session is gone; SIGTERM, then SIGKILL
#
# Safety, the same for all: a root is canonicalised and refused when it is itself a symlink; a
# candidate is an entry found without following symlinks and is re-checked (inside the root, not a
# symlink) right before removal; removal is by the explicit path from the list just computed, never
# a glob; a rule that cannot read its inputs skips and logs; unknown keeps.

# Sets _CC_DJ_RET_ROOT to the canonical root; fails (and logs) when the root cannot be trusted.
_cc_dj_ret_root() {  # <rule> <dir>
  local rule="$1" dir="$2" real
  _CC_DJ_RET_ROOT=""
  if [ -z "$dir" ] || [ "${dir#/}" = "$dir" ]; then _cc_dj_log "retention: rule=$rule skipped: root '$dir' is not an absolute path"; return 1; fi
  dir="${dir%/}"
  if [ -L "$dir" ]; then _cc_dj_log "retention: rule=$rule skipped: root $dir is a symlink"; return 1; fi
  if [ ! -d "$dir" ]; then _cc_dj_log "retention: rule=$rule skipped: root $dir does not exist"; return 1; fi
  real="$(cd -P "$dir" 2>/dev/null && pwd -P)" || { _cc_dj_log "retention: rule=$rule skipped: cannot read root $dir"; return 1; }
  # Owned by us, and not writable by group or others: anyone who can write the root can swap an
  # entry for a symlink between the listing and the removal.
  local own mode
  read -r own mode < <(/usr/bin/stat -f '%u %Lp' "$real" 2>/dev/null) || own=""
  case "$own$mode" in ''|*[!0-9' ']*) _cc_dj_log "retention: rule=$rule skipped: cannot stat root $real"; return 1 ;; esac
  if [ "$own" != "${CC_DJ_RET_UID:-$(id -u)}" ] || [ $(( 8#$mode & 8#022 )) -ne 0 ]; then
    _cc_dj_log "retention: rule=$rule skipped: root $real is owned by uid $own with mode $mode (it must be ours and not writable by group or others)"
    return 1
  fi
  _CC_DJ_RET_ROOT="$real"
}

# The effective mode of a rule: its knob, off stays off, a bad value is shadow, report forces shadow.
_cc_dj_ret_mode() {  # <value>
  case "$1" in
    off) echo off ;;
    apply) if [ "${_CC_DJ_RET_REPORT:-0}" = 1 ]; then echo shadow; else echo apply; fi ;;
    *) echo shadow ;;
  esac
}

_cc_dj_ret_num() {  # <name> <value> <min>: prints the number, or fails with a log line
  case "$2" in ''|*[!0-9]*) _cc_dj_log "retention: $1=$2 is not a whole number; its rule is skipped"; return 1 ;; esac
  [ "$((10#$2))" -ge "$3" ] || { _cc_dj_log "retention: $1=$2 is under $3; its rule is skipped"; return 1; }
  echo $((10#$2))
}

# One line per rule: bytes in the rule's own words, and in GiB.
_cc_dj_ret_report() {  # <rule> <mode> <candidates> <bytes> <removed> [detail]
  local gib
  gib="$(awk -v b="${4:-0}" 'BEGIN{printf "%.3f", b/1073741824}')"
  _cc_dj_log "retention: rule=$1 mode=$2 candidates=$3 bytes=${4:-0} gib=$gib removed=$5${6:+ $6}"
}

_cc_dj_ret_spot() {  # <rule> <text>
  local slog="${CC_DJ_SPOTCHECK_LOG:-$HOME/.cc-reaper/logs/spotcheck-disk-janitor.log}"
  mkdir -p "$(dirname "$slog")" 2>/dev/null || true
  printf '[%s] run=%s step=retention rule=%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S')" "${_CC_DJ_RET_RUN:-0}" "$1" "$2" >> "$slog" 2>/dev/null || true
}

# True when the time budget of this retention run is spent.
_cc_dj_ret_over_budget() { [ "$SECONDS" -ge "${_CC_DJ_RET_DEADLINE:-0}" ]; }

_cc_dj_ret_bytes_of() {  # <path>: allocated bytes, 0 when unreadable
  du -sk "$1" 2>/dev/null | awk 'NR==1 && $1 ~ /^[0-9]+$/ { printf "%d", $1 * 1024; found=1 } END { if (!found) printf "0" }'
}

# Removes the paths in NUL-separated $2 under canonical root $1, one explicit path at a time, by
# retention-helper.py: kind d removes a directory tree, f a single regular file and the directories
# that removal emptied. Both walk fd-relative
# (O_NOFOLLOW on every component, root ownership and mode re-checked on the descriptor), so a parent
# swapped for a symlink after the listing cannot redirect the delete; bash only hands over the list.
# Sets _CC_DJ_RET_REMOVED.
_cc_dj_ret_remove_list() {  # <root> <list> <kind>
  local root="${1:?}" list="${2:?}" kind="${3:?}" helper out line left
  _CC_DJ_RET_REMOVED=0
  case "$kind" in d|f) ;; *) return 0 ;; esac
  helper="${CC_DJ_RET_HELPER:-$(dirname "${BASH_SOURCE[0]}")/retention-helper.py}"
  if [ ! -r "$helper" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_log "retention: $helper or python3 not found; nothing removed"; return 0
  fi
  left=$(( ${_CC_DJ_RET_DEADLINE:-0} - SECONDS )); [ "$left" -ge 1 ] || left=1
  out="$(python3 -I "$helper" remove --root "$root" --list "$list" --seconds "$left" --kind "$kind" 2>&1)" || {
    _cc_dj_log "retention: removal failed: $(printf '%s' "$out" | tail -1)"; return 0; }
  while IFS= read -r line; do
    case "$line" in
      REMOVED*) _CC_DJ_RET_REMOVED=$((_CC_DJ_RET_REMOVED + 1)) ;;
      REFUSED*|ERR*) _cc_dj_log "retention: $(printf '%s' "$line" | tr '\t' ' ')" ;;
    esac
  done <<< "$out"
  return 0
}

_cc_dj_ret_gcloud() {
  local mode days root list n bytes=0
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_GCLOUD_MODE")"; [ "$mode" = off ] && return 0
  days="$(_cc_dj_ret_num CC_DJ_RET_GCLOUD_DAYS "$CC_DJ_RET_GCLOUD_DAYS" 1)" || return 0
  _cc_dj_ret_root gcloud-logs "$CC_DJ_RET_GCLOUD_DIR" || return 0
  root="$_CC_DJ_RET_ROOT"
  list="$CC_DJ_STATE_DIR/retention.$$.gcloud"
  # -type f without -L: a symlink is not listed, and none is descended.
  if ! find "$root" -type f -mmin +"$((days * 1440))" -print0 > "$list" 2>/dev/null; then
    _cc_dj_log "retention: rule=gcloud-logs skipped: cannot list $root"; rm -f "$list"; return 0
  fi
  n="$(tr -cd '\000' < "$list" | wc -c | tr -d ' ')"
  if [ "$n" -gt 0 ]; then
    bytes="$(xargs -0 /usr/bin/stat -f %z < "$list" 2>/dev/null | awk '{ s += $1 } END { printf "%d", s }')"
  fi
  _cc_dj_ret_spot gcloud-logs "mode=$mode count=$n bytes=$bytes root=$root"
  if [ "$mode" = apply ] && [ "$n" -gt 0 ]; then
    _cc_dj_ret_remove_list "$root" "$list" f
    _cc_dj_ret_report gcloud-logs apply "$n" "$bytes" "$_CC_DJ_RET_REMOVED" "older_than=${days}d"
  else
    _cc_dj_ret_report gcloud-logs "$mode" "$n" "$bytes" 0 "older_than=${days}d"
  fi
  rm -f "$list"
}

_cc_dj_ret_release_owner() {
  local mode keep hours root list all p m n bytes=0 b recent
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_RELEASE_MODE")"; [ "$mode" = off ] && return 0
  keep="$(_cc_dj_ret_num CC_DJ_RET_RELEASE_KEEP "$CC_DJ_RET_RELEASE_KEEP" 0)" || return 0
  hours="$(_cc_dj_ret_num CC_DJ_RET_RELEASE_RECENT_HOURS "$CC_DJ_RET_RELEASE_RECENT_HOURS" 1)" || return 0
  _cc_dj_ret_root release-owner "$CC_DJ_RET_RELEASE_DIR" || return 0
  root="$_CC_DJ_RET_ROOT"
  list="$CC_DJ_STATE_DIR/retention.$$.release"; all="$CC_DJ_STATE_DIR/retention.$$.release.all"
  : > "$list"
  if ! find "$root" -mindepth 1 -maxdepth 1 -type d -print0 > "$all" 2>/dev/null; then
    _cc_dj_log "retention: rule=release-owner skipped: cannot list $root"; rm -f "$list" "$all"; return 0
  fi
  # Newest first by the directory's own mtime; the first KEEP are kept whatever their age.
  local ranked="$CC_DJ_STATE_DIR/retention.$$.release.rank" i=0
  while IFS= read -r -d '' p; do
    case "$p" in *$'\n'*) continue ;; esac
    m="$(/usr/bin/stat -f %m "$p" 2>/dev/null)" || continue
    printf '%s\t%s\n' "$m" "$p"
  done < "$all" | sort -rn > "$ranked"
  while IFS=$'\t' read -r m p; do
    i=$((i + 1))
    [ "$i" -gt "$keep" ] || continue
    # Anything inside modified within the window keeps the run; a walk that fails keeps it too.
    recent="$(find "$p" -mmin -"$((hours * 60))" -print -quit 2>/dev/null)" || continue
    [ -z "$recent" ] || continue
    printf '%s\0' "$p" >> "$list"
  done < "$ranked"
  n="$(tr -cd '\000' < "$list" | wc -c | tr -d ' ')"
  while IFS= read -r -d '' p; do
    b="$(_cc_dj_ret_bytes_of "$p")"; bytes=$((bytes + b))
    _cc_dj_ret_spot release-owner "item=$p bytes=$b"
  done < "$list"
  if [ "$mode" = apply ] && [ "$n" -gt 0 ]; then
    _cc_dj_ret_remove_list "$root" "$list" d
    _cc_dj_ret_report release-owner apply "$n" "$bytes" "$_CC_DJ_RET_REMOVED" "keep=$keep recent=${hours}h"
  else
    _cc_dj_ret_report release-owner "$mode" "$n" "$bytes" 0 "keep=$keep recent=${hours}h"
  fi
  rm -f "$list" "$all" "$ranked"
}

# Session ids that count as live, one per line (a pid-alive record's id, plus every UUID on a
# running command line). Fails when the records or the process list cannot be read, or when a
# claude process runs while no record is live (the record format moved).
_cc_dj_ret_live_ids() {
  local dir="${CC_DJ_SESSIONS_DIR:-$HOME/.claude/sessions}"
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -I - "$dir" <<'PY'
import json, os, re, subprocess, sys
d = sys.argv[1]
if not os.path.isdir(d):
    sys.exit(1)
ids, records = set(), 0
for n in os.listdir(d):
    if not re.match(r"^\d+\.json$", n):
        continue
    try:
        rec = json.load(open(os.path.join(d, n)))
        pid = int(rec["pid"])
    except Exception:
        sys.exit(1)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        continue
    except PermissionError:
        pass
    records += 1
    if rec.get("sessionId"):
        ids.add(rec["sessionId"])
out = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True)
if out.returncode != 0 or not out.stdout.strip():
    sys.exit(1)
ids |= set(re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out.stdout))
if records == 0 and subprocess.run(["pgrep", "-x", "claude"], capture_output=True).returncode == 0:
    sys.exit(1)
print("\n".join(sorted(ids)))
PY
}

_cc_dj_ret_scratchpads() {
  local mode days root list all p sid live snap why n bytes=0 b lsof_bin
  local kept_live=0 kept_held=0 kept_prot=0 kept_recent=0
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_SCRATCH_MODE")"; [ "$mode" = off ] && return 0
  days="$(_cc_dj_ret_num CC_DJ_RET_SCRATCH_DAYS "$CC_DJ_RET_SCRATCH_DAYS" 1)" || return 0
  _cc_dj_ret_root scratchpads "$CC_DJ_RET_SCRATCH_ROOT" || return 0
  root="$_CC_DJ_RET_ROOT"
  # Liveness first: without it nothing is judged (unknown means keep).
  if ! live="$(_cc_dj_ret_live_ids 2>/dev/null)"; then
    _cc_dj_log "retention: rule=scratchpads skipped: live sessions cannot be read; every scratchpad is kept"; return 0
  fi
  lsof_bin="${CC_DJ_RET_LSOF:-lsof}"
  snap="$CC_DJ_STATE_DIR/retention.$$.lsof"
  if ! command -v "$lsof_bin" >/dev/null 2>&1 || ! "$lsof_bin" -nP -Fn > "$snap" 2>/dev/null || ! grep -q '^n/' "$snap"; then
    _cc_dj_log "retention: rule=scratchpads skipped: lsof cannot report open files; every scratchpad is kept"; rm -f "$snap"; return 0
  fi
  list="$CC_DJ_STATE_DIR/retention.$$.scratch"; all="$CC_DJ_STATE_DIR/retention.$$.scratch.all"
  : > "$list"
  if ! find "$root" -mindepth 2 -maxdepth 2 -type d -print0 > "$all" 2>/dev/null; then
    _cc_dj_log "retention: rule=scratchpads skipped: cannot list $root"; rm -f "$list" "$all" "$snap"; return 0
  fi
  while IFS= read -r -d '' p; do
    if _cc_dj_ret_over_budget; then _cc_dj_log "retention: rule=scratchpads time budget spent; the rest waits"; break; fi
    sid="${p##*/}"
    case "$sid" in
      [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;;
      *) continue ;;
    esac
    # Newest mtime inside (the directory included) must be older than the window; a failed walk keeps it.
    if ! why="$(find "$p" -mmin -"$((days * 1440))" -print -quit 2>/dev/null)"; then kept_recent=$((kept_recent + 1)); continue; fi
    [ -z "$why" ] || { kept_recent=$((kept_recent + 1)); continue; }
    if printf '%s\n' "$live" | grep -qxF -- "$sid"; then kept_live=$((kept_live + 1)); continue; fi
    if grep -qxF -- "n$p" "$snap" || grep -qF -- "n$p/" "$snap"; then kept_held=$((kept_held + 1)); continue; fi
    if _cc_dj_protected_tree "$p" >/dev/null; then kept_prot=$((kept_prot + 1)); continue; fi
    printf '%s\0' "$p"
  done < "$all" > "$list"
  rm -f "$snap" "$all"
  n="$(tr -cd '\000' < "$list" | wc -c | tr -d ' ')"
  while IFS= read -r -d '' p; do
    b="$(_cc_dj_ret_bytes_of "$p")"; bytes=$((bytes + b))
    _cc_dj_ret_spot scratchpads "item=$p bytes=$b"
  done < "$list"
  why="older_than=${days}d kept_live=$kept_live kept_held=$kept_held kept_protected=$kept_prot kept_recent=$kept_recent"
  if [ "$mode" = apply ] && [ "$n" -gt 0 ]; then
    _cc_dj_ret_remove_list "$root" "$list" d
    _cc_dj_ret_report scratchpads apply "$n" "$bytes" "$_CC_DJ_RET_REMOVED" "$why"
  else
    _cc_dj_ret_report scratchpads "$mode" "$n" "$bytes" 0 "$why"
  fi
  rm -f "$list"
}

_cc_dj_ret_projects() {
  local mode days root helper list out kind name why n=0 bytes=0 b kept=0
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_PROJECTS_MODE")"; [ "$mode" = off ] && return 0
  days="$(_cc_dj_ret_num CC_DJ_RET_PROJECTS_DAYS "$CC_DJ_RET_PROJECTS_DAYS" 1)" || return 0
  _cc_dj_ret_root projects "$CC_DJ_RET_PROJECTS_DIR" || return 0
  root="$_CC_DJ_RET_ROOT"
  helper="${CC_DJ_RET_HELPER:-$(dirname "${BASH_SOURCE[0]}")/retention-helper.py}"
  if [ ! -r "$helper" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_log "retention: rule=projects skipped: $helper or python3 not found"; return 0
  fi
  list="$CC_DJ_STATE_DIR/retention.$$.projects"; : > "$list"
  out="$(python3 -I "$helper" projects --root "$root" --days "$days" --match="$CC_DJ_RET_PROJECTS_MATCH" 2>&1)" || {
    _cc_dj_log "retention: rule=projects skipped: helper failed"; rm -f "$list"; return 0; }
  while IFS=$'\t' read -r kind name why; do
    case "$kind" in
      CAND)
        # An encoded name holds only letters, digits and dashes; anything else is not ours.
        case "$name" in ''|*[!A-Za-z0-9-]*) continue ;; esac
        b="$(_cc_dj_ret_bytes_of "$root/$name")"; bytes=$((bytes + b)); n=$((n + 1))
        printf '%s\0' "$root/$name" >> "$list"
        _cc_dj_ret_spot projects "item=$root/$name bytes=$b reason=$why" ;;
      KEEP) kept=$((kept + 1)) ;;
      ERR) _cc_dj_log "retention: rule=projects $name" ;;
    esac
  done <<< "$out"
  if [ "$mode" = apply ] && [ "$n" -gt 0 ]; then
    _cc_dj_ret_remove_list "$root" "$list" d
    _cc_dj_ret_report projects apply "$n" "$bytes" "$_CC_DJ_RET_REMOVED" "quiet=${days}d kept_worktree_named=$kept"
  else
    _cc_dj_ret_report projects "$mode" "$n" "$bytes" 0 "quiet=${days}d kept_worktree_named=$kept"
  fi
  rm -f "$list"
}

_cc_dj_ret_subagents() {
  local mode root helper out line kind rest cand=0 bytes=0 removed=0 detail="" left b dry=() label=apply
  mode="$(_cc_dj_ret_mode apply)"
  [ "$mode" = apply ] || { dry=(--dry-run); label=dry-run; }
  _cc_dj_ret_root subagent-transcripts "$CC_DJ_RET_SUBAGENTS_DIR" || return 0
  root="$_CC_DJ_RET_ROOT"
  helper="${CC_DJ_RET_HELPER:-$(dirname "${BASH_SOURCE[0]}")/retention-helper.py}"
  if [ ! -r "$helper" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_log "retention: rule=subagent-transcripts skipped: $helper or python3 not found"; return 0
  fi
  left=$(( ${_CC_DJ_RET_DEADLINE:-0} - SECONDS )); [ "$left" -ge 1 ] || left=1
  out="$(python3 -I "$helper" subagents ${dry[@]+"${dry[@]}"} --root "$root" --settings "$CC_DJ_RET_SUBAGENTS_SETTINGS" --home "$HOME" --seconds "$left" 2>&1)" || {
    _cc_dj_log "retention: rule=subagent-transcripts skipped: helper failed: $(printf '%s' "$out" | tail -1)"; return 0; }
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    kind="${line%%$'\t'*}"; rest="${line#*$'\t'}"
    case "$kind" in
      WOULD-DELETE|DELETED)
        b="$(printf '%s' "$rest" | sed -n 's/.*bytes=\([0-9][0-9]*\)$/\1/p')"; case "$b" in ''|*[!0-9]*) b=0 ;; esac
        cand=$((cand + 1)); bytes=$((bytes + b)); [ "$kind" = DELETED ] && removed=$((removed + 1))
        [ "$kind" = WOULD-DELETE ] && _cc_dj_log "retention: rule=subagent-transcripts $(printf '%s' "$line" | tr '\t' ' ')" ;;
      SESSION) _cc_dj_log "retention: rule=subagent-transcripts $rest" ;;
      SKIPPED) _cc_dj_log "retention: rule=subagent-transcripts skipped: $rest"; return 0 ;;
      SUMMARY) detail="${rest#candidates=* bytes=* removed=* }" ;;
      REFUSED|ERR) _cc_dj_log "retention: rule=subagent-transcripts $kind $(printf '%s' "$rest" | tr '\t' ' ')" ;;
    esac
  done <<< "$out"
  _cc_dj_ret_report subagent-transcripts "$label" "$cand" "$bytes" "$removed" "$detail"
}

_cc_dj_ret_go_cache() {
  local mode act_gb interval dir stamp now last free_kb bytes=0 rc=0 detail
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_GOCACHE_MODE")"; [ "$mode" = off ] && return 0
  act_gb="$(_cc_dj_ret_num CC_DJ_RET_GOCACHE_ACT_GB "$CC_DJ_RET_GOCACHE_ACT_GB" 1)" || return 0
  interval="$(_cc_dj_ret_num CC_DJ_RET_GOCACHE_INTERVAL_SECONDS "$CC_DJ_RET_GOCACHE_INTERVAL_SECONDS" 60)" || return 0
  dir="${CC_DJ_RET_GOCACHE_DIR:-}"
  if [ -z "$dir" ]; then
    command -v go >/dev/null 2>&1 || { _cc_dj_log "retention: rule=go-cache skipped: go not found"; return 0; }
    dir="$(go env GOCACHE 2>/dev/null)"
  fi
  _cc_dj_ret_root go-cache "$dir" || return 0
  dir="$_CC_DJ_RET_ROOT"
  free_kb="$(_cc_dj_free_kb)"
  case "$free_kb" in ''|*[!0-9]*) _cc_dj_log "retention: rule=go-cache skipped: free space unreadable"; return 0 ;; esac
  if [ "$free_kb" -ge $(( act_gb * 1048576 )) ]; then
    _cc_dj_ret_report go-cache "$mode" 0 0 0 "free=$(_cc_dj_fmt_kb_delta "$free_kb") is not under ${act_gb}GB"; return 0
  fi
  stamp="$CC_DJ_STATE_DIR/retention-go-cache.stamp"
  now="$(date +%s)"
  last="$(/usr/bin/stat -f %m "$stamp" 2>/dev/null || echo 0)"
  if [ $(( now - last )) -lt "$interval" ]; then
    _cc_dj_ret_report go-cache "$mode" 0 0 0 "free=$(_cc_dj_fmt_kb_delta "$free_kb") but cleaned within ${interval}s (stamp)"; return 0
  fi
  bytes="$(_cc_dj_ret_bytes_of "$dir")"
  case "${CC_DJ_RET_GO_BUSY:-}" in
    1) _cc_dj_ret_report go-cache "$mode" 0 0 0 "a go build or test is running; not cleaning (cache_bytes=$bytes)"; return 0 ;;
    0) ;;
    *) if _cc_dj_ret_go_running; then
         _cc_dj_ret_report go-cache "$mode" 0 0 0 "a go build or test is running; not cleaning (cache_bytes=$bytes)"; return 0
       fi ;;
  esac
  _cc_dj_ret_spot go-cache "mode=$mode bytes=$bytes dir=$dir free_kb=$free_kb"
  if [ "$mode" = apply ]; then
    command -v go >/dev/null 2>&1 || { _cc_dj_log "retention: rule=go-cache skipped: go not found"; return 0; }
    _cc_dj_run_bounded 600 env GOCACHE="$dir" go clean -cache >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then touch "$stamp"; detail="free_trigger=${act_gb}GB"; else detail="go clean failed rc=$rc"; fi
    _cc_dj_ret_report go-cache apply 1 "$bytes" "$([ "$rc" -eq 0 ] && echo 1 || echo 0)" "$detail"
  else
    _cc_dj_ret_report go-cache "$mode" 1 "$bytes" 0 "free_trigger=${act_gb}GB"
  fi
}

# Is a go build or test compiling right now. Its own function so the process probe stays one
# plain pattern match (it only reads the process table; it signals nothing).
_cc_dj_ret_go_running() {
  pgrep -f 'go (build|test|run|vet)|/pkg/tool/.*/(compile|link)' >/dev/null 2>&1
}

# The python rules print one line per item; the log gets the totals and every stop.
_cc_dj_ret_helper_rule() {  # <rule> <mode> <helper args...>
  local rule="$1" mode="$2" helper out line kind rest cand=0 bytes=0 removed=0 b
  shift 2
  helper="${CC_DJ_RET_HELPER:-$(dirname "${BASH_SOURCE[0]}")/retention-helper.py}"
  if [ ! -r "$helper" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_log "retention: rule=$rule skipped: $helper or python3 not found"; return 0
  fi
  out="$(python3 -I "$helper" "$@" 2>&1)" || { _cc_dj_log "retention: rule=$rule skipped: helper failed: $(printf '%s' "$out" | tail -1)"; return 0; }
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    kind="${line%%$'\t'*}"; rest="${line#*$'\t'}"
    case "$kind" in
      WOULD-REMOVE|REMOVED)
        b="$(printf '%s' "$rest" | awk -F'\t' '{print $2}')"; case "$b" in ''|*[!0-9]*) b=0 ;; esac
        cand=$((cand + 1)); bytes=$((bytes + b)); [ "$kind" = REMOVED ] && removed=$((removed + 1))
        _cc_dj_ret_spot "$rule" "$kind $(printf '%s' "$rest" | tr '\t' ' ')" ;;
      WOULD-STOP|STOPPED)
        cand=$((cand + 1)); [ "$kind" = STOPPED ] && removed=$((removed + 1))
        _cc_dj_ret_spot "$rule" "$kind $(printf '%s' "$rest" | tr '\t' ' ')"
        _cc_dj_log "retention: rule=$rule $kind $(printf '%s' "$rest" | tr '\t' ' ')" ;;
      KEEP) _cc_dj_ret_spot "$rule" "KEEP $(printf '%s' "$rest" | tr '\t' ' ')" ;;
      ERR) _cc_dj_log "retention: rule=$rule $rest" ;;
    esac
  done <<< "$out"
  _cc_dj_ret_report "$rule" "$mode" "$cand" "$bytes" "$removed"
}

_cc_dj_ret_evidence() {
  local mode days cdays
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_EVIDENCE_MODE")"; [ "$mode" = off ] && return 0
  days="$(_cc_dj_ret_num CC_DJ_RET_EVIDENCE_DAYS "$CC_DJ_RET_EVIDENCE_DAYS" 1)" || return 0
  cdays="$(_cc_dj_ret_num CC_DJ_RET_CODEX_DAYS "$CC_DJ_RET_CODEX_DAYS" 0)" || return 0
  _cc_dj_ret_helper_rule evidence "$mode" evidence --mode "$([ "$mode" = apply ] && echo apply || echo shadow)" \
    --days "$days" --codex-days "$cdays" --repo "$CC_DJ_RET_EVIDENCE_REPO" --gh "${CC_DJ_RET_GH:-gh}" \
    --root "helmway:$CC_DJ_RET_HELMWAY_DIR" --root "handoffs:$CC_DJ_RET_HANDOFFS_DIR" \
    --root "worktrees:$CC_DJ_RET_CODEX_WORKTREES_DIR" --root "archived:$CC_DJ_RET_CODEX_ARCHIVED_DIR"
}

_cc_dj_ret_dev_processes() {
  local mode hours idle grace
  mode="$(_cc_dj_ret_mode "$CC_DJ_RET_DEV_MODE")"; [ "$mode" = off ] && return 0
  hours="$(_cc_dj_ret_num CC_DJ_RET_DEV_MIN_AGE_HOURS "$CC_DJ_RET_DEV_MIN_AGE_HOURS" 0)" || return 0
  idle="$(_cc_dj_ret_num CC_DJ_RET_DEV_IDLE_DAYS "$CC_DJ_RET_DEV_IDLE_DAYS" 0)" || return 0
  grace="$(_cc_dj_ret_num CC_DJ_RET_DEV_GRACE_SECONDS "$CC_DJ_RET_DEV_GRACE_SECONDS" 0)" || return 0
  _cc_dj_ret_helper_rule dev-processes "$mode" devprocs --mode "$([ "$mode" = apply ] && echo apply || echo shadow)" \
    --min-age-hours "$hours" --idle-days "$idle" --grace "$grace" --base "$CC_DJ_RET_DEV_BASE" \
    --sessions-dir "${CC_DJ_SESSIONS_DIR:-$HOME/.claude/sessions}" --match="$CC_DJ_RET_DEV_MATCH"
}

# Entry: every rule once, each under the shared time budget. Never fails the caller.
_cc_dj_retention() {  # [--report]
  _CC_DJ_RET_REPORT=0
  [ "${1:-}" = --report ] && _CC_DJ_RET_REPORT=1
  _cc_dj_init_dirs || return 0
  if [ "$CC_DJ_RETENTION" = off ]; then _cc_dj_log "retention: CC_DJ_RETENTION=off; not run"; return 0; fi
  _CC_DJ_RET_RUN="$(date -u '+%Y%m%dT%H%M%SZ')-$$"
  # The uid a rule root must belong to; exported so the helper judges roots the same way.
  CC_DJ_RET_UID="${CC_DJ_RET_UID:-$(id -u)}"; export CC_DJ_RET_UID
  case "$CC_DJ_RET_BUDGET_SECONDS" in ''|*[!0-9]*) _cc_dj_log "retention: CC_DJ_RET_BUDGET_SECONDS=$CC_DJ_RET_BUDGET_SECONDS is not a number; not run"; return 0 ;; esac
  _CC_DJ_RET_DEADLINE=$(( SECONDS + 10#$CC_DJ_RET_BUDGET_SECONDS ))
  _cc_dj_log "retention: start run=$_CC_DJ_RET_RUN report_only=$_CC_DJ_RET_REPORT"
  _cc_dj_ret_gcloud
  _cc_dj_ret_release_owner
  _cc_dj_ret_scratchpads
  _cc_dj_ret_projects
  _cc_dj_ret_subagents
  _cc_dj_ret_go_cache
  _cc_dj_ret_evidence
  _cc_dj_ret_dev_processes
  _cc_dj_log "retention: end run=$_CC_DJ_RET_RUN"
  return 0
}

# ---------------------------------------------------------------------------
# --check mode
# ---------------------------------------------------------------------------
_cc_dj_check() {
  _cc_dj_init_dirs || return 1
  local free_pct
  free_pct="$(_cc_dj_free_pct)"
  _cc_dj_log "check: disk free=${free_pct}% threshold=${CC_DJ_DISK_MIN_PCT}%"
  # Alongside the disk work, not after it: memory is short exactly when the disk is too, and
  # behind the low-disk trim and the growth watch the pass ran 30+ minutes late or not at all
  # in an hour (2026-10-05, 14:47). Its claim checks take minutes per worktree.
  local dev_server_pid orphan_proc_pid
  _cc_dj_dev_server_reap &
  dev_server_pid=$!
  _cc_dj_orphan_proc_reap &
  orphan_proc_pid=$!

  local snapshots
  snapshots="$(_cc_dj_tm_snapshots)"
  if [ -n "$snapshots" ]; then
    _cc_dj_log "check: TM snapshots present:"
    while IFS= read -r s; do
      _cc_dj_log "  com.apple.TimeMachine.${s}.local"
    done <<< "$snapshots"
  fi

  # Told before the hourly reclaims below, not after: host temp alone may spend its 600 s
  # tmpdir budget (stima-api#7106), and a filling disk must not wait that long for its notice.
  if [ "$free_pct" -lt "$CC_DJ_DISK_MIN_PCT" ]; then
    _cc_dj_log "check: BELOW threshold — free=${free_pct}% < ${CC_DJ_DISK_MIN_PCT}%"
    if [ -n "$snapshots" ]; then
      _cc_dj_log "check: TM snapshot pin detected; consider: tmutil thinlocalsnapshots / --clean"
    fi
    if _cc_dj_cooldown_ok; then
      _cc_dj_notify "disk free ${free_pct}% — run disk-janitor --clean"
      _cc_dj_cooldown_touch
      _cc_dj_log "check: notification sent (cooldown reset)"
    else
      _cc_dj_log "check: notification suppressed (within cooldown)"
    fi
  else
    _cc_dj_log "check: OK — free=${free_pct}% >= ${CC_DJ_DISK_MIN_PCT}%"
  fi

  # Reported on every check, not only below threshold. This is the one target whose
  # contents are somebody's abandoned work rather than a rebuildable cache, so the
  # operator gets to see it accumulating well before free space forces the question.
  _cc_dj_report_stale_tmp_dirs
  # Hourly, because a headless-Chrome script can leave 10 GB of profiles in two days and
  # the weekly clean is too late for it (2026-09-30). Each item is proved abandoned first.
  _cc_dj_host_temp_reap
  _cc_dj_chrome_clones clean
  _cc_dj_builder_prune_daily
  _cc_dj_template_prune_daily
  _cc_dj_orbstack_report
  # Age-expired byproducts of our own tooling, before the act so it sees the space they freed.
  _cc_dj_retention

  # By GB, apart from the % notice above: 30 GB is 6% of this host's volume.
  _cc_dj_low_disk_act "$(_cc_dj_free_kb)"
  # The go build cache, whatever the free space: over its size ceiling, or under the soft floor.
  _cc_dj_go_build_guard
  # Last, because it can spend its budget plus one per-target timeout, and a disk that is
  # filling must not wait that long for its alert.
  _cc_dj_growth_watch
  wait "$dev_server_pid" 2>/dev/null || true
  wait "$orphan_proc_pid" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# --clean helpers
# ---------------------------------------------------------------------------

# Log bytes freed by a removal target (best-effort via du before removal).
# Usage: _cc_dj_du_bytes <path>  → prints integer bytes or "?"
_cc_dj_du_bytes() {
  local path="$1"
  if [ -e "$path" ]; then
    du -sk "$path" 2>/dev/null | awk '{print $1 * 1024}' || echo "?"
  else
    echo "0"
  fi
}

# `_cc_dj_clean_target` logs a non-zero return and then returns success itself,
# because for a cache target "rc may be fine" is genuinely true. It is not true of
_cc_dj_clean_target() {
  local label="$1"
  shift
  # "$@" is the command to run
  _cc_dj_log "clean: running target '${label}'"
  local out rc=0 before after
  before="$(_cc_dj_free_kb)"
  out=$("$@" 2>&1) || rc=$?
  [ -n "$out" ] && printf '%s\n' "$out" >> "$CC_DJ_LOG"
  after="$(_cc_dj_free_kb)"
  local freed
  freed="$(_cc_dj_fmt_kb_delta "$(( ${after:-0} - ${before:-0} ))")"
  CC_DJ_RAN=$(( CC_DJ_RAN + 1 ))
  if [ "$rc" -eq 0 ]; then
    _cc_dj_log "clean: target '${label}' done (freed=${freed})"
  else
    _cc_dj_log "clean: target '${label}' returned non-zero (rc=${rc}, may be fine, freed=${freed})"
  fi
}

# KiB, the unit the size floor is expressed in. `_cc_dj_du_bytes` exists but prints
# "?" on failure, and "?" in an arithmetic comparison is a syntax error, not a skip.
_cc_dj_du_kib() {
  # `head -1`, because `du -sk` echoes the path back and a path containing a newline
  # therefore produces two lines. The second one made this print `2048\nDocuments`,
  # `[ … -ge … ]` failed as "illegal number", and the candidate was dropped by a gate
  # that was supposed to be measuring its size. Safe direction, silent, and wrong.
  du -sk "$1" 2>/dev/null | head -1 | awk '{print $1 + 0; found=1} END {if (!found) print 0}'
}

# Emit one path per line: a directory directly under a temp root that is stale, large,
# unheld, and not something git still points at. Every gate is a reason to *skip*,
# because the failure mode here is deleting work, not leaving a cache behind - so the
# report and the clean share this one enumerator and no skip is silent.
#
# Deliberately not matched by name. A name pattern would have to guess which prefixes
# agents use, and the twelve found here shared no prefix at all.
# Is lsof usable at all? Its exit status cannot answer that: measured on macOS,
# `lsof -Fn +D` returns 1 both for a populated directory (42 result lines) and for an
# empty one, so a status check either skips always or never. Ask it something whose
# answer is known instead - this process has a working directory - and treat an lsof
# that cannot report that as an lsof that cannot report anything.
#
# A probe that has not been shown to see a positive case cannot be trusted when it
# reports nothing, and "nothing is held" is the single answer here that authorises
# `rm -rf`.
_cc_dj_lsof_usable() {
  command -v lsof >/dev/null 2>&1 || return 1
  lsof -p "$$" -d cwd -Fn 2>/dev/null | grep -q '^n/' || return 1
  return 0
}

# Emit one NUL-terminated path per candidate: a directory directly under a temp root
# that is stale, large, unheld, and holds no git repository.
#
# NUL and not newline, all the way to the consumers. A newline-delimited contract
# re-creates at the reader the exact split this function works to avoid at the
# writer - `/private/tmp` is world-writable, and a directory may be called anything. Every gate is a reason to *skip*,
# because the failure mode here is deleting work, not leaving a cache behind.
#
# Diagnostics go to stderr, never stdout. This function's stdout IS the deletion
# list, so a log line written to it becomes a path somebody tries to remove.
#
# Deliberately not matched by name. A name pattern would have to guess which prefixes
# agents use, and the twelve found on the reporting host shared no prefix at all.
# A bare repository carries no `.git`; it IS the git directory. Checked by the three
# entries git itself requires, so an ordinary directory that happens to hold a file
# called `HEAD` does not qualify.
_cc_dj_looks_bare() {
  [ -f "$1/HEAD" ] && [ -d "$1/objects" ] && [ -d "$1/refs" ]
}

# Does any of these `HEAD` paths sit in a real bare repository?
# Does any of these `HEAD` paths sit in a real bare repository? Reads a NUL-delimited
# FILE, so a repository under a path containing a newline is confirmed as itself
# rather than as fragments that happen to name nothing.
_cc_dj_any_bare_parent() {
  local h
  while IFS= read -r -d '' h; do
    [ -n "$h" ] || continue
    _cc_dj_looks_bare "${h%/HEAD}" && return 0
  done < "$1"
  return 1
}

_cc_dj_stale_tmp_dirs() {
  local root root_real d d_parent d_real held cwd recent listing repo_hit head_hits min_kb age roots=()
  age="$CC_DJ_TMP_AGE_DAYS"
  min_kb=$(( CC_DJ_TMP_MIN_MB * 1024 ))

  # Read the fields rather than word-splitting an unquoted expansion: a configured
  # root containing a space was split into two nonexistent roots and skipped in
  # silence, which is the "clean machine" quiet this target exists to remove. The
  # unquoted form was also subject to globbing.
  local IFS=:
  read -ra roots <<< "$CC_DJ_TMP_DIRS"
  unset IFS

  for root in ${roots[@]+"${roots[@]}"}; do
    [ -n "$root" ] || continue
    # Trailing slashes off, `/` kept. `find` emits children as `<root>/name` with a
    # single separator, so a configured `/private/tmp/` made the direct-child pattern
    # `/private/tmp//*` and every candidate was silently skipped - the report went
    # quiet for a root that was perfectly fine, which is the failure this whole file
    # is about.
    while [ "${root%/}" != "$root" ] && [ "$root" != "/" ]; do root="${root%/}"; done
    if [ ! -d "$root" ] || [ ! -r "$root" ]; then
      echo "disk-janitor: temp root unusable, scanned nothing: $root" >&2
      continue
    fi
    if ! _cc_dj_lsof_usable; then
      echo "disk-janitor: lsof cannot report open files; skipped $root rather than assume nothing is held" >&2
      continue
    fi
    # One lsof for the whole root rather than one per directory: `+D` walks the tree,
    # and per-directory it is quadratic on exactly the hosts that need this most.
    # `-F0n`: NUL-terminated fields, so a field cannot be split by its own content.
    held="$(lsof -F0n +D "$root" 2>/dev/null | tr '\0' '\n' | sed -n 's/^n//p')"

    # NUL-delimited, through a FILE, and every candidate re-checked afterwards.
    #
    # `/private/tmp` is world-writable and a directory name may contain a newline. A
    # line-delimited listing split `$'\nDocuments'` into two candidates, the second
    # of them the bare relative path `Documents` - which a manual run from $HOME
    # would resolve against the wrong directory entirely, and whose open handles are
    # of course absent from an lsof inventory taken over /private/tmp.
    #
    # A file rather than `listing="$(find … -print0)"`, because command substitution
    # STRIPS NUL bytes: that version threw away the delimiters that made it safe and
    # split on newlines again, exactly as before. The file keeps the NULs and keeps
    # find's exit status, and both are load-bearing - one so a name cannot forge a
    # second candidate, the other so a failed listing is not read as an empty root.
    #
    # The root listing also gets the same treatment as everything else here: a `find`
    # that fails produces no directories, and "no directories" is indistinguishable
    # from "nothing to clean" unless somebody says so.
    # Resolved, and the resolved form is what gets enumerated. `find` defaults to
    # `-P` and will not descend a symlink named on the command line, so a configured
    # `/tmp` - which IS a symlink to `/private/tmp` on macOS, and the spelling most
    # people would use - passed every directory check and then produced an empty
    # listing. The report said there was nothing there. There was 7.9 GB.
    root_real="$( (cd -P "$root" 2>/dev/null && pwd) || echo "$root" )"
    root="$root_real"
    listing="$(mktemp "${TMPDIR:-/tmp}/cc-dj-list.XXXXXX")" || {
      echo "disk-janitor: could not create a work file, scanned nothing: $root" >&2
      continue
    }
    if ! find "$root" -maxdepth 1 -mindepth 1 -type d -print0 >"$listing" 2>/dev/null; then
      echo "disk-janitor: could not list temp root, scanned nothing: $root" >&2
      rm -f "$listing"
      continue
    fi

    while IFS= read -r -d '' d; do
      [ -n "$d" ] || continue
      # Belt and braces: whatever the traversal produced, act only on something that
      # really is a direct child of the root we were asked to scan.
      case "$d" in "$root"/*) ;; *) continue ;; esac
      d_parent="$( (cd -P "$d/.." 2>/dev/null && pwd) || echo "" )"
      [ "$d_parent" = "$root_real" ] || continue

      # Any git repository anywhere in the candidate, and bare ones too.
      #
      # `-f "$d/.git"` matched a gitfile alone, so a plain clone - whose `.git` is a
      # directory, and whose unpushed commits exist nowhere else - passed the one
      # gate meant to catch it, while a linked worktree whose commits survive on a
      # branch was caught. Backwards. `-e "$d/.git"` then fixed the clone but still
      # only looked at the top level, so `/private/tmp/session/repo/.git` was invisible
      # and the whole container went; and a bare repository has no `.git` at all.
      #
      # Bounded to depth 3: a scratch checkout parks its repository at the top or one
      # or two levels down, and an unbounded walk here runs over every candidate on
      # every check. A find that FAILS keeps the candidate, for the same reason as
      # everywhere else in this function.
      if ! repo_hit="$(find "$d" -maxdepth 3 -name .git -print -quit 2>/dev/null)"; then
        echo "disk-janitor: could not scan for git repositories, kept: $d" >&2
        continue
      fi
      [ -n "$repo_hit" ] && continue

      # Bare repositories, at the top level and nested. A bare repo has no `.git` for
      # the search above to find, and checking only `$d` missed `$d/session/repo.git`
      # - an old, large, unheld candidate whose unique commits would go with it.
      #
      # Found by STRUCTURE, not by name. The `.git` suffix is a convention and
      # nothing enforces it - `git init --bare repo` produces a perfectly ordinary
      # `repo/`, which a name filter walks straight past. The search is for the `HEAD`
      # file every git directory has, and each hit is confirmed by the three entries
      # git actually requires, which is also what stops a stray file called HEAD from
      # pinning a candidate forever.
      _cc_dj_looks_bare "$d" && continue
      # `-print0` into a file, for the same reason the root listing uses one: command
      # substitution strips NULs, and `-print` alone lets a path split itself so the
      # confirmation runs against fragments rather than against the repository.
      head_hits="$(mktemp "${TMPDIR:-/tmp}/cc-dj-heads.XXXXXX")" || {
          echo "disk-janitor: could not create a work file, kept: $d" >&2
        continue
      }
      if ! find "$d" -maxdepth 4 -type f -name HEAD -print0 >"$head_hits" 2>/dev/null; then
          echo "disk-janitor: could not scan for bare repositories, kept: $d" >&2
        rm -f "$head_hits"
        continue
      fi
      if _cc_dj_any_bare_parent "$head_hits"; then rm -f "$head_hits"; continue; fi
      rm -f "$head_hits"

      # Staleness is a property of the subtree, not of the directory entry. A
      # directory's mtime advances only when its DIRECT entries change, so a
      # container whose children are written to constantly still reads as stale.
      # `/private/tmp/claude-501` on the reporting host is exactly that: the
      # scratchpad root for every live session, its mtime moving only when a new
      # project appears, 720 MB of in-use files that the top-level test called
      # three days idle.
      #
      # `-mtime -N`, not `-newermt "-N days"`. POSIX `-mtime` works in BSD find, GNU
      # find and bfs alike; the relative-timestamp form is a GNU extension that bfs
      # - a drop-in `find` many developers have on PATH - rejects outright. Measured
      # on the reporting host: the gate errored, printed nothing, and an empty result
      # reads as "nothing recent here", which is the answer that authorises deletion.
      # `/private/tmp/claude-501`, 720 MB of live session scratchpads, was left
      # standing only by the lsof gate behind it.
      #
      # A find that FAILS keeps the directory. Empty output from a failed probe is
      # not evidence that the tree is idle, and this is the check standing between a
      # live tree and `rm -rf`.
      if ! recent="$(find "$d" -mtime -"$age" -print -quit 2>/dev/null)"; then
        echo "disk-janitor: could not test staleness, kept: $d" >&2
        continue
      fi
      [ -n "$recent" ] && continue

      # Prefix match on the literal string. `grep "^$d_real\(/\|$\)"` put an
      # unescaped path into a regex: `/private/tmp/foo*` became `fo` + zero-or-more
      # `o`, matched nothing, and a directory a process held open was emitted for
      # deletion. `/private/tmp` is world-writable, so nothing constrains the names
      # in it. `.`, `+` and `[1]` merely over-matched - wrong in the safe direction -
      # but `*` and an unmatched `[` fail toward deleting.
      # A name lsof would escape cannot be checked against its inventory, so it is
      # never cleared. macOS lsof reports `weird<LF>name` as the eight characters
      # `weird\nname`, so the comparison below never matches the real path and the
      # directory reads as unheld. Nothing is deleted here any more, but a report
      # that names a tree somebody is actively using is a report people stop reading.
      case "$d" in
        *[$'\n\t\r\\']*)
          echo "disk-janitor: name cannot be matched against lsof output, kept: $d" >&2
          continue ;;
      esac
      d_real="$( (cd -P "$d" 2>/dev/null && pwd) || echo "$d" )"
      local skip=0
      while IFS= read -r cwd; do
        [ -n "$cwd" ] || continue
        case "$cwd" in
          "$d_real"|"$d_real"/*) skip=1; break ;;
        esac
      done <<EOF
$held
EOF
      [ "$skip" -eq 1 ] && continue

      [ "$(_cc_dj_du_kib "$d")" -ge "$min_kb" ] 2>/dev/null || continue
      printf '%s\0' "$d"
    done < "$listing"
    rm -f "$listing"
  done
}

_cc_dj_report_stale_tmp_dirs() {
  local d n=0 kb=0
  while IFS= read -r -d '' d; do
    [ -n "$d" ] || continue
    n=$(( n + 1 )); kb=$(( kb + $(_cc_dj_du_kib "$d") ))
    _cc_dj_log "check: stale temp checkout ${d} ($(_cc_dj_du_bytes "$d") bytes)"
  done < <(_cc_dj_stale_tmp_dirs)
  [ "$n" -gt 0 ] && _cc_dj_log "check: ${n} stale temp checkout(s), $(( kb / 1024 )) MB — review them and remove by hand; --clean does not touch these"
  return 0
}

_cc_dj_chrome_clones() {
  local mode="${1:-check}" script="${CC_DJ_CHROME_CLONE_SCRIPT:-$HOME/.cc-reaper/chrome-clone-janitor.py}"
  if [ ! -r "$script" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_skip "Chrome code-sign clones (script or python3 not found)"
    return 0
  fi
  _cc_dj_clean_target "Chrome code-sign clones (${mode})" python3 "$script" "$mode" \
    --min-age-days "$CC_DJ_CHROME_CLONE_MIN_AGE_DAYS"
}

_cc_dj_host_temp_reap() {
  local script="${CC_DJ_HOST_TEMP_SCRIPT:-$HOME/.cc-reaper/host-temp-reaper.py}"
  [ "$CC_DJ_HOST_TEMP_REAP" = 0 ] && return 0
  if [ ! -r "$script" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_skip "host temp reclaim (script or python3 not found)"
    return 0
  fi
  _cc_dj_clean_target "host temp: orphaned headless Chrome, cdp profiles, wrangler logs, test build copies, finished job venvs" \
    python3 "$script" clean --idle-minutes "$CC_DJ_HOST_TEMP_IDLE_MINUTES"
}

# Hourly: dev servers left serving nothing hold memory, not disk - five unbound preview
# trees for one worktree held 2.7 GB while swap was full (2026-10-04, stima-api#3337).
# dev-server-reaper.py proves each one abandoned; report lists them, apply stops them and
# comments what it stopped on CC_DJ_ALERT_ISSUE. Trees that do serve are only listed.
_cc_dj_dev_server_reap() {
  local script="${CC_DJ_DEV_SERVER_SCRIPT:-$HOME/.cc-reaper/dev-server-reaper.py}" out rc=0 stopped
  case "$CC_DJ_DEV_SERVER_REAP" in
    off) return 0 ;;
    report|apply) ;;
    *) _cc_dj_log "dev servers: CC_DJ_DEV_SERVER_REAP=$CC_DJ_DEV_SERVER_REAP is not off, report or apply; not run"; return 0 ;;
  esac
  case "$CC_DJ_DEV_SERVER_MIN_HOURS" in ''|*[!0-9]*) _cc_dj_log "dev servers: CC_DJ_DEV_SERVER_MIN_HOURS=$CC_DJ_DEV_SERVER_MIN_HOURS is not a number; not run"; return 0 ;; esac
  if [ ! -r "$script" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_skip "dev servers (script or python3 not found)"
    return 0
  fi
  out="$(python3 "$script" "$CC_DJ_DEV_SERVER_REAP" --min-hours "$((10#$CC_DJ_DEV_SERVER_MIN_HOURS))" 2>&1)" || rc=$?
  while IFS= read -r stopped; do [ -n "$stopped" ] && _cc_dj_log "dev servers: $stopped"; done <<< "$out"
  [ "$rc" -eq 0 ] || return 0
  stopped="$(printf '%s\n' "$out" | grep '^STOPPED ' || true)"
  [ -n "$stopped" ] || return 0
  _cc_dj_alert "dev servers" "cc-reaper disk-janitor stopped dev servers that served nothing on $(hostname -s) at $(date '+%Y-%m-%dT%H:%M:%S%z'):
$stopped
$(printf '%s\n' "$out" | tail -1)
Still serving (listed only, not stopped):
$(printf '%s\n' "$out" | grep '^SERVING ' || echo '- none')"
}

# Hourly: processes no live Claude Code session owns (dev servers, proxies and shells of a dead
# session, found by the session id in their environment) and a live session's own Bash-tool shells
# stuck in a wait loop. 2026-11-18: load 98-127 at 0% CPU, 23 stale shells of one live session
# (stima-api#9007). orphan-process-reaper.py stops only on positive evidence the owner is dead or
# the loop is stale; report lists, apply stops. A failure here never fails the janitor.
_cc_dj_orphan_proc_reap() {
  local script="${CC_DJ_ORPHAN_PROC_SCRIPT:-$HOME/.cc-reaper/orphan-process-reaper.py}" out rc=0 line age_bound
  case "$CC_DJ_ORPHAN_PROC_REAP" in
    off) return 0 ;;
    report|apply) ;;
    *) _cc_dj_log "orphan processes: CC_DJ_ORPHAN_PROC_REAP=$CC_DJ_ORPHAN_PROC_REAP is not off, report or apply; not run"; return 0 ;;
  esac
  case "$CC_DJ_ORPHAN_PROC_LOOP_HOURS" in ''|*[!0-9]*) _cc_dj_log "orphan processes: CC_DJ_ORPHAN_PROC_LOOP_HOURS=$CC_DJ_ORPHAN_PROC_LOOP_HOURS is not a number; not run"; return 0 ;; esac
  case "$CC_DJ_ORPHAN_PROC_SPIN_MINUTES" in ''|*[!0-9]*) _cc_dj_log "orphan processes: CC_DJ_ORPHAN_PROC_SPIN_MINUTES=$CC_DJ_ORPHAN_PROC_SPIN_MINUTES is not a number; not run"; return 0 ;; esac
  # Compared after strip and lower-case; any value but off or apply is shadow, so a misspelt knob never
  # skips the older verdicts (stima-api#12429). One line names a value that was not written as one of the three.
  age_bound="$(printf '%s' "$CC_DJ_PROC_AGE_BOUND" | tr '[:upper:]' '[:lower:]' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  case "$age_bound" in off|apply) ;; *) age_bound=shadow ;; esac
  [ "$age_bound" = "$CC_DJ_PROC_AGE_BOUND" ] || \
    _cc_dj_log "orphan processes: CC_DJ_PROC_AGE_BOUND=$CC_DJ_PROC_AGE_BOUND is not off, shadow or apply as written; read as $age_bound"
  if [ ! -r "$script" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_skip "orphan processes (script or python3 not found)"
    return 0
  fi
  # Bounded: a hung ps or lsof must not hold --check, which waits for this pass. Unbuffered, so the
  # lines printed before the bound fires are still logged.
  out="$(_cc_dj_run_bounded 600 python3 -u "$script" "$CC_DJ_ORPHAN_PROC_REAP" --loop-hours "$((10#$CC_DJ_ORPHAN_PROC_LOOP_HOURS))" \
    --spin-minutes "$((10#$CC_DJ_ORPHAN_PROC_SPIN_MINUTES))" --age-bound "$age_bound" 2>&1)" || rc=$?
  while IFS= read -r line; do [ -n "$line" ] && _cc_dj_log "orphan processes: $line"; done <<< "$out"
  [ "$rc" -eq 0 ] || _cc_dj_log "orphan processes: stopped early (rc=$rc)"
  return 0
}

# Once per day from the hourly check: builder cache grew 24.7 GB in two days here
# (2026-09-30) while the weekly prune only reaches 168h. BuildKit never prunes a record
# a running build holds, so this cannot break a build in flight; it only makes the next
# cold one slower.
_cc_dj_builder_prune_daily() {
  local stamp="${CC_DJ_STATE_DIR%/}/builder-prune-daily.stamp"
  [ "$CC_DJ_BUILDER_PRUNE_UNTIL" = off ] && return 0
  if [ -f "$stamp" ] && [ $(( $(date +%s) - $(stat -f %m "$stamp" 2>/dev/null || stat -c %Y "$stamp") )) -lt 86400 ]; then
    return 0
  fi
  if ! command -v docker >/dev/null 2>&1; then
    _cc_dj_skip "daily builder prune (docker not found)"
    return 0
  fi
  if ! docker info >/dev/null 2>&1; then
    _cc_dj_skip "daily builder prune (daemon unreachable)"
    return 0
  fi
  _cc_dj_clean_target "docker builder cache unused ${CC_DJ_BUILDER_PRUNE_UNTIL}+" \
    docker builder prune --force --filter "until=${CC_DJ_BUILDER_PRUNE_UNTIL}"
  touch "$stamp"
}

# The go build cache, trimmed by age and never emptied. `go clean -cache` every week removed
# 28.6 GB on 2026-09-13 and 10.8 GB on 2026-09-20 on one host, and every session rebuilt
# from cold: three days later 14 GB of the 27 GB cache was that rebuild, never used again,
# against a 6 GB hot set. It also removed the subdirectories a running build writes into.
# Go refreshes an entry's mtime when it uses it and deletes entries unused for five days
# itself; this deletes the same files - `<hash>-a` and `<hash>-d` in the two-hex-digit
# subdirectories - sooner, and not while a build runs. Top-level files stay: deleting an
# old `testexpire.txt` would make test results it had expired valid again.
_cc_dj_go_cache_trim() {
  if ! command -v go >/dev/null 2>&1; then
    _cc_dj_skip "go build cache (go not found)"
    return 0
  fi
  case "$CC_DJ_GO_CACHE_TRIM_DAYS" in
    # Not a skip: the cache has one owner, and on this host it is not this janitor. Two
    # reclaimers with different rules on one cache is how the top-level files came to be
    # deleted by the other one while this one kept them.
    off)
      _cc_dj_log "go build cache: owned by another reclaimer here (CC_DJ_GO_CACHE_TRIM_DAYS=off)"
      return 0 ;;
    ''|*[!0-9]*|0|0*)
      _cc_dj_skip "go build cache (CC_DJ_GO_CACHE_TRIM_DAYS=$CC_DJ_GO_CACHE_TRIM_DAYS is not a positive whole number)"
      return 0 ;;
  esac
  local dir
  dir="$(go env GOCACHE 2>/dev/null)"
  if [ "${dir#/}" = "$dir" ] || [ ! -d "$dir" ]; then
    _cc_dj_skip "go build cache (go env GOCACHE is not a directory path: '${dir}')"
    return 0
  fi
  # `(^|/)go `, so `cargo build` is not a go build.
  if pgrep -f '(^|/)go (build|test|run|vet|install|generate)( |$)|/pkg/tool/[^ ]*/(compile|link|asm|cgo)( |$)' >/dev/null 2>&1; then
    _cc_dj_skip "go build cache (a go build or test is running)"
    return 0
  fi
  _cc_dj_clean_target "go build cache (unused ${CC_DJ_GO_CACHE_TRIM_DAYS}d+)" \
    _cc_dj_go_cache_age_trim "$dir" "$(( CC_DJ_GO_CACHE_TRIM_DAYS * 1440 ))"
}

# The trim itself: the files, then the `<hash>-d` directories (_cc_dj_go_cache_dirs), each removed whole.
# Status 0 only when both finished.
_cc_dj_go_cache_age_trim() {  # <cache> <age minutes>
  local dir="$1" age="$2" d rc=0 dirs
  find "$dir" -mindepth 2 -maxdepth 2 -path "$dir/[0-9a-f][0-9a-f]/*" -type f \
    \( -name '*-a' -o -name '*-d' \) -mmin +"$age" -delete || rc=$?
  dirs="$(mktemp "${TMPDIR:-/tmp}/go-cache-dirs.XXXXXX")" || return 1
  if _cc_dj_go_cache_dirs "$dir" "$age" > "$dirs"; then
    while IFS= read -r -d '' d; do rm -rf -- "${d:?}" || rc=$?; done < "$dirs"
  else
    rc=1
  fi
  rm -f "$dirs"
  return "$rc"
}

# Every process's full command line (`ww`: an MCP server's path into ~/.npm/_npx is long, and
# a truncated one would not name the install it runs from). A listing that fails or comes
# back empty - it always holds at least ps itself - returns non-zero, and a caller that
# would delete on "nothing names it" must then delete nothing.
_cc_dj_proc_cmdlines() {
  local out
  out="$(ps -axww -o command= 2>/dev/null)" && [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

# Every path this user's processes hold: open files, working directories and running
# binaries, one `lsof -u` for all of them. Non-zero when lsof cannot be trusted (see
# `_cc_dj_lsof_usable`) or reports nothing, which it never does for a live user.
_cc_dj_open_files() {
  _cc_dj_lsof_usable || return 1
  local out
  out="$(lsof -u "$(id -u)" -Fn 2>/dev/null | sed -n 's/^n//p')"
  [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

# Is a path named by a command line (substring) or held by a process (the path or anything
# under it)? Both spellings: lsof reports the resolved path, a command line the one it was
# given. Usage: _cc_dj_path_in_use <path> <command lines> <open paths>
_cc_dj_path_in_use() {
  local real p
  real="$(cd "$1" 2>/dev/null && pwd -P)" || real="$1"
  for p in "$1" "$real"; do
    case "$2" in *"$p"*) return 0 ;; esac
    case $'\n'"$3"$'\n' in *$'\n'"$p"$'\n'*|*$'\n'"$p"/*) return 0 ;; esac
  done
  return 1
}

# The npm content cache (~/.npm/_cacache: `npm cache clean` removes only that). Sessions and
# MCP servers are its only users here - CI slots keep their own inside their containers. An
# install reading it mid-run is one thing to wait for; an npx cold start, an `npm exec` that
# the install pattern rightly ignores, writes it too, so an open file under it is the other.
# Long-running npx servers hold no cache file and do not keep the weekly clean off.
_cc_dj_npm_cache_clean() {
  if [ "$CC_DJ_NPM_CACHE" = off ]; then
    _cc_dj_log "npm cache: off (CC_DJ_NPM_CACHE=off)"
    return 0
  fi
  if ! command -v npm >/dev/null 2>&1; then
    _cc_dj_skip "npm cache clean (npm not found)"
    return 0
  fi
  local procs files cache="$HOME/.npm/_cacache"
  if ! procs="$(_cc_dj_proc_cmdlines)"; then
    _cc_dj_skip "npm cache clean (process listing failed)"
    return 0
  fi
  # npm's own title (`npm ci`), or node running the npm shim or npm-cli.js; flags may come
  # before the command. `.npm/` in an npx path is preceded by a dot, so it does not match.
  if printf '%s\n' "$procs" | grep -Eq '(^|[ /])npm(-cli\.js)?( +-[^ ]+)* +(install|i|it|install-test|ci|cit|ic|clean-install|install-ci-test|update|up|upgrade|add)( |$)'; then
    _cc_dj_skip "npm cache clean (an npm install is running)"
    return 0
  fi
  if ! files="$(_cc_dj_open_files)"; then
    _cc_dj_skip "npm cache clean (open-file listing failed)"
    return 0
  fi
  if _cc_dj_path_in_use "$cache" "" "$files"; then
    _cc_dj_skip "npm cache clean (a process has a file open under $cache)"
    return 0
  fi
  _cc_dj_clean_target "npm cache clean" npm cache clean --force
}

# An npx install nothing modified within CC_DJ_NPX_TRIM_DAYS and no process names or holds.
# Usage: _cc_dj_npx_idle <dir> <command lines> <open paths>
_cc_dj_npx_idle() {
  local recent
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  # A find that fails proves nothing about age.
  recent="$(find "$1" -mmin -"$(( CC_DJ_NPX_TRIM_DAYS * 1440 ))" -print -quit 2>/dev/null)" || return 1
  [ -z "$recent" ] || return 1
  ! _cc_dj_path_in_use "$1" "$2" "$3"
}

# Removes the npx installs it is given, each only if it is a child of ~/.npm/_npx and still
# idle by a fresh listing taken just before it goes - the scan may be seconds old. Renamed
# first, in one step, to a dot-named tombstone the scan never selects, so an npx starting
# meanwhile finds the install absent and reinstalls it rather than finding half of it.
_cc_dj_npx_remove() {
  local d procs files tomb
  for d in "$@"; do
    case "$d" in "$HOME/.npm/_npx/"?*) ;; *) continue ;; esac
    if ! procs="$(_cc_dj_proc_cmdlines)" || ! files="$(_cc_dj_open_files)"; then
      echo "kept $d (listing failed on recheck)"
      continue
    fi
    if ! _cc_dj_npx_idle "$d" "$procs" "$files"; then
      echo "kept $d (in use or modified since the scan)"
      continue
    fi
    tomb="$HOME/.npm/_npx/.trash-${d##*/}-$$"
    if [ -e "$tomb" ] || ! mv -- "$d" "$tomb"; then
      echo "kept $d (could not rename it to $tomb)"
      continue
    fi
    rm -rf -- "$tomb" && echo "removed $d"
  done
}

# npx installs, one directory per package set under ~/.npm/_npx, that nothing has modified
# within CC_DJ_NPX_TRIM_DAYS and no running process names or holds. Long-running MCP servers
# run from these for days without writing to them, so age alone would delete a live server's
# code: a command line, working directory or open file inside the install keeps it.
_cc_dj_npx_trim() {
  case "$CC_DJ_NPX_TRIM_DAYS" in
    off)
      _cc_dj_log "npx installs: off (CC_DJ_NPX_TRIM_DAYS=off)"
      return 0 ;;
    ''|*[!0-9]*|0|0*)
      _cc_dj_skip "npx installs (CC_DJ_NPX_TRIM_DAYS=$CC_DJ_NPX_TRIM_DAYS is not a positive whole number)"
      return 0 ;;
  esac
  local root="$HOME/.npm/_npx"
  if [ ! -d "$root" ]; then
    _cc_dj_skip "npx installs (path not found: $root)"
    return 0
  fi
  local procs files
  if ! procs="$(_cc_dj_proc_cmdlines)"; then
    _cc_dj_skip "npx installs (process listing failed)"
    return 0
  fi
  if ! files="$(_cc_dj_open_files)"; then
    _cc_dj_skip "npx installs (open-file listing failed)"
    return 0
  fi
  # A tombstone whose removing process is gone was left by a run killed mid-removal; nothing
  # else will finish it. One whose process lives is still being removed.
  local d victims=()
  for d in "$root"/.trash-*-[0-9]*; do
    [ -d "$d" ] && [ ! -L "$d" ] || continue
    case "${d##*-}" in ''|*[!0-9]*) continue ;; esac
    kill -0 "${d##*-}" 2>/dev/null || rm -rf -- "$d"
  done
  # `*` skips dot-names, so a tombstone is never taken for an install.
  for d in "$root"/*; do
    _cc_dj_npx_idle "$d" "$procs" "$files" && victims+=("$d")
  done
  _cc_dj_clean_target "npx installs (unmodified ${CC_DJ_NPX_TRIM_DAYS}d+)" _cc_dj_npx_remove "${victims[@]}"
}

# The Go module cache, emptied only when the disk is short. Unlike the build cache it is not
# trimmed by age - go keeps no usage time per module - so the whole of it goes, and every
# session re-downloads; that is worth it only under pressure. `go clean -modcache` and never
# a hand-rolled removal: the cache is written read-only and go knows how to remove it.
_cc_dj_go_modcache() {
  if [ "$CC_DJ_GO_MODCACHE" = off ]; then
    _cc_dj_log "go module cache: off (CC_DJ_GO_MODCACHE=off)"
    return 0
  fi
  local free
  free="$(_cc_dj_free_pct)"
  if ! [ "$free" -lt "$CC_DJ_DISK_MIN_PCT" ] 2>/dev/null; then
    _cc_dj_log "go module cache: not under pressure (free=${free}% >= ${CC_DJ_DISK_MIN_PCT}%), untouched"
    return 0
  fi
  if ! command -v go >/dev/null 2>&1; then
    _cc_dj_skip "go module cache (go not found)"
    return 0
  fi
  # As the build-cache trim, plus the module readers: `go mod`, `get`, `list`, `work`, any of
  # them after `-C <dir>`, and gopls, which loads modules for as long as an editor is open.
  # pgrep exits 1 for no match; anything above that is a listing that failed and proves nothing.
  local rc=0
  pgrep -f '(^|/)go( -C [^ ]+)? (build|test|run|vet|install|generate|mod|get|list|work)( |$)|(^|/)gopls( |$)|/pkg/tool/[^ ]*/(compile|link|asm|cgo)( |$)' >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 0 ]; then
    _cc_dj_skip "go module cache (a go build or toolchain process is running)"
    return 0
  elif [ "$rc" -ne 1 ]; then
    _cc_dj_skip "go module cache (process listing failed, rc=$rc)"
    return 0
  fi
  _cc_dj_clean_target "go module cache (disk pressure)" go clean -modcache
}

# Which configured path grew, and whose it is. Free space alone says only that something
# did, so every incident used to start with a manual `du` hunt. growth-watch.py samples a
# rotating, budgeted subset of targets per run and prints `ALERT:growth` lines; this logs
# them and raises one notification per cooldown. Read-only.
_cc_dj_growth_watch() {
  local script="${CC_DJ_GROWTH_SCRIPT:-$HOME/.cc-reaper/growth-watch.py}" out line alert="" rc=0
  if [ ! -r "$script" ] || ! command -v python3 >/dev/null 2>&1; then
    _cc_dj_skip "growth watch (script or python3 not found)"
    return 0
  fi
  out="$(python3 "$script" 2>&1)" || rc=$?
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    _cc_dj_log "$line"
    case "$line" in
      ALERT:growth*) [ -n "$alert" ] || alert="${line#ALERT:growth }" ;;
    esac
  done <<< "$out"
  [ "$rc" -eq 0 ] || _cc_dj_log "growth: watch exited rc=$rc; its samples may be incomplete"
  if [ -n "$alert" ]; then
    if _cc_dj_cooldown_ok growth; then
      _cc_dj_notify "storage grew: $alert"
      _cc_dj_cooldown_touch growth
    else
      _cc_dj_log "growth: notification suppressed (within cooldown)"
    fi
  fi
}

_cc_dj_orbstack_report() {
  if ! command -v orb >/dev/null 2>&1; then
    _cc_dj_skip "OrbStack inventory (orb not found)"
    return 0
  fi
  local status
  status="$(orb status 2>&1)" || { _cc_dj_skip "OrbStack inventory (status failed)"; return 0; }
  _cc_dj_log "OrbStack status: ${status//$'\n'/; }"
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    _cc_dj_skip "OrbStack Docker inventory (daemon unreachable)"
    return 0
  fi
  local df
  df="$(docker system df 2>&1)" || { _cc_dj_skip "OrbStack Docker inventory (docker system df failed)"; return 0; }
  printf '%s\n' "$df" >> "$CC_DJ_LOG"
  _cc_dj_log "OrbStack Docker inventory recorded; volumes remain protected"
}

_cc_dj_clean_dir() {
  local label="$1"
  local path="$2"
  [ -z "$path" ] && { _cc_dj_log "SKIP ${label} (empty path)"; return 0; }
  if [ ! -e "$path" ]; then
    _cc_dj_skip "${label} (path not found: ${path})"
    return
  fi
  # Two numbers, because they answer different questions and their gap is informative.
  # `du` says how large the directory was; the free-space delta says how much the volume
  # actually got back. They diverge when a process still holds a deleted file open - the
  # blocks are not reclaimed until it closes - so reporting only `du` overstates the
  # saving, which is the failure this target's accounting was added to prevent. The
  # command targets already measure the delta; this one now measures the same way.
  local bytes before after freed
  bytes="$(_cc_dj_du_bytes "$path")"
  before="$(_cc_dj_free_kb)"
  rm -rf "$path"
  after="$(_cc_dj_free_kb)"
  freed="$(_cc_dj_fmt_kb_delta "$(( ${after:-0} - ${before:-0} ))")"
  CC_DJ_RAN=$(( CC_DJ_RAN + 1 ))
  _cc_dj_log "clean: removed '${label}' size=${bytes} bytes freed=${freed}"
}

# Dangling images: built layers no tag points at any more. Reported, never removed.
#
# On a host shared with CI runner slots and other sessions' local stacks, an untagged
# image is still somebody's build, and removing another user's resources is what a
# shared host's operator forbids. Its last removal-era run freed 0 B. The count and the
# command that lists them are enough for whoever owns them.
#
# The inventory's own status is checked before its output is believed: a daemon that
# went away after the `docker info` probe makes `docker images` fail and print nothing,
# and reading that as "no dangling images" reports a target as done when nothing was
# examined.
_cc_dj_docker_report_dangling() {
  local ids ls_rc=0 count
  ids="$(docker images -f dangling=true -q 2>/dev/null)" || ls_rc=$?
  if [ "$ls_rc" -ne 0 ]; then
    echo "docker images failed (rc=$ls_rc); nothing examined"
    return "$ls_rc"
  fi
  count="$(printf '%s\n' "$ids" | grep . | sort -u | grep -c .)"
  [ "$count" -gt 0 ] || { echo "no dangling images"; return 0; }
  echo "$count dangling images; not removed"
  echo "  review with: docker images -f dangling=true"
  return 0
}

# Unreferenced volumes with docker-generated-looking names: 64 lowercase hex characters,
# referenced by no container.
#
# Reported, never removed. The name is the only signal available - `docker volume inspect`
# exposes no "anonymous" flag, and a user-created volume carries the same empty Labels and
# Options as a daemon-created one - and `docker volume create <name>` accepts a 64-hex name
# from anyone. So the name cannot establish provenance, an unreferenced volume is not the
# same as an abandoned one, and deleting on that inference risks persistent data for space
# an operator can reclaim by hand in one command.
#
# Reporting is not a lesser version of this target, it is the correct one. The premise of
# this change is that a janitor which cannot see is indistinguishable from a clean machine;
# what it is not is a licence to act on what it cannot establish.
_cc_dj_docker_report_dead_anon_volumes() {
  # Same reason as the image inventory: an empty volume list from a dead daemon is
  # indistinguishable from a machine with no volumes unless the producer's status is kept.
  local names ls_rc=0
  names="$(docker volume ls --format '{{.Name}}' 2>/dev/null)" || ls_rc=$?
  if [ "$ls_rc" -ne 0 ]; then
    echo "docker volume ls failed (rc=$ls_rc); nothing examined"
    return "$ls_rc"
  fi
  local dead
  dead="$(printf '%s\n' "$names" | python3 -c '
import json, re, subprocess, sys

names = [n.strip() for n in sys.stdin if n.strip()]
anon = [n for n in names if re.fullmatch(r"[0-9a-f]{64}", n)]
if not anon:
    sys.exit(0)

# Every producer is checked before its output is believed. An unreadable container
# inventory yields an empty reference set, and an empty reference set makes every
# such volume look unreferenced. Silence is never read as "nothing".
ps = subprocess.run(["docker", "ps", "-aq"], capture_output=True, text=True)
if ps.returncode != 0:
    sys.exit(1)
ids = ps.stdout.split()
used = set()
if ids:
    ins = subprocess.run(["docker", "inspect", *ids], capture_output=True, text=True)
    if ins.returncode != 0:
        sys.exit(1)
    try:
        parsed = json.loads(ins.stdout or "[]")
    except ValueError:
        sys.exit(1)
    if len(parsed) != len(ids):
        sys.exit(1)
    for c in parsed:
        for m in c.get("Mounts") or []:
            if m.get("Name"):
                used.add(m["Name"])

# chr(10), not an escape. This python is nested inside a shell single-quoted string
# inside a command substitution, and an escaped newline survives that stack as a literal
# backslash-n: the whole list became one physical line and `grep -c .` reported 1 no
# matter how many volumes there were - wrong exactly when the count starts to matter.
print(chr(10).join(n for n in anon if n not in used))
')" || { echo "container inventory unreadable; reporting nothing"; return 1; }
  [ -n "$dead" ] || { echo "no unreferenced anonymous-looking volumes"; return 0; }
  local count
  count="$(printf '%s\n' "$dead" | grep -c .)"
  echo "$count unreferenced volumes with docker-generated-looking names; not removed"
  echo "  a 64-hex name can also be one you chose, so review before removing:"
  echo "  docker volume ls --format '{{.Name}}' | grep -E '^[0-9a-f]{64}\$'"
  return 0
}

# ---------------------------------------------------------------------------
# --clean mode
# ---------------------------------------------------------------------------
_cc_dj_clean() {
  _cc_dj_init_dirs || return 1
  # Per run, not per source. This file is meant to be sourced, and counters initialised only
  # at load time make a second `_cc_dj_clean` in the same shell report cumulative totals -
  # the accounting added to make a skipped run legible would itself become wrong.
  CC_DJ_RAN=0
  CC_DJ_SKIPPED=0
  local free_before free_after
  free_before="$(_cc_dj_free_pct)"
  _cc_dj_log "clean: starting — disk free=${free_before}%"

  _cc_dj_go_cache_trim

  # Worktree-preserving pressure trim. The cc-reaper janitor owns the holder and
  # Claude/Codex claim checks; this caller only decides when to request the
  # operation. It runs before dependency/download targets so a low-disk host can
  # release tens of gigabytes of ignored node_modules without removing a branch,
  # worktree, or active session. Report-only is still the default for direct
  # janitor invocations; this target is apply-gated by disk pressure here.
  if [ "$CC_DJ_TRIM_WORKTREES" = 1 ] && [ "$free_before" -lt "$CC_DJ_DISK_MIN_PCT" ]; then
    local worktree_janitor="$HOME/.cc-reaper/worktree-janitor.sh"
    if [ -x "$worktree_janitor" ]; then
      _cc_dj_clean_target "worktree regenerable trim" \
        "$worktree_janitor" --trim-regenerable --apply
    else
      _cc_dj_skip "worktree regenerable trim ($worktree_janitor not found)"
    fi
  else
    _cc_dj_log "clean: worktree regenerable trim skipped (pressure=${free_before}%/${CC_DJ_DISK_MIN_PCT}%, enabled=${CC_DJ_TRIM_WORKTREES})"
  fi

  # -- yarn cache clean -------------------------------------------------------
  if command -v yarn >/dev/null 2>&1; then
    _cc_dj_clean_target "yarn cache clean" yarn cache clean
  else
    _cc_dj_skip "yarn cache clean (yarn not found)"
  fi

  # -- pip3 cache purge -------------------------------------------------------
  if command -v pip3 >/dev/null 2>&1; then
    _cc_dj_clean_target "pip3 cache purge" pip3 cache purge
  else
    _cc_dj_skip "pip3 cache purge (pip3 not found)"
  fi

  # -- brew cleanup -s --------------------------------------------------------
  if command -v brew >/dev/null 2>&1; then
    _cc_dj_clean_target "brew cleanup -s" brew cleanup -s
  else
    _cc_dj_skip "brew cleanup -s (brew not found)"
  fi

  # -- bun pm cache rm --------------------------------------------------------
  if command -v bun >/dev/null 2>&1; then
    # bun refuses every `pm` command outside a package ("No package.json was found"),
    # and launchd runs this from /, so it returned rc=1 every week. An empty package in
    # a throwaway directory satisfies it; the cache it clears is still the global one.
    local bun_dir
    if bun_dir="$(mktemp -d "${TMPDIR:-/tmp}/cc-dj-bun.XXXXXX")" && printf '{}\n' > "$bun_dir/package.json"; then
      _cc_dj_clean_target "bun pm cache rm" sh -c 'cd "$1" && exec bun pm cache rm' sh "$bun_dir"
      rm -f "$bun_dir/package.json"; rmdir "$bun_dir" 2>/dev/null
    else
      _cc_dj_skip "bun pm cache rm (no temp directory)"
    fi
  else
    _cc_dj_skip "bun pm cache rm (bun not found)"
  fi

  _cc_dj_npm_cache_clean
  _cc_dj_npx_trim

  # -- Spotify cache ----------------------------------------------------------
  local spotify_cache="$HOME/Library/Caches/com.spotify.client"
  _cc_dj_clean_dir "Spotify cache" "$spotify_cache"

  # -- ToDesktop ShipIt cache -------------------------------------------------
  local todesktop_cache="$HOME/Library/Caches/com.todesktop.230313mzl4w4u92.ShipIt"
  _cc_dj_clean_dir "ToDesktop ShipIt cache" "$todesktop_cache"

  # -- CoreSimulator caches ---------------------------------------------------
  local sim_cache="$HOME/Library/Developer/CoreSimulator/Caches"
  _cc_dj_clean_dir "CoreSimulator caches" "$sim_cache"

  # -- docker: dangling images and unreferenced anonymous volumes -------------
  #
  # Not `docker system prune -af`. That removes every image no running container holds,
  # which on a development host reaches images that take hours to rebuild and pinned
  # versions kept on purpose - neither of which "rebuilds automatically on next use",
  # the property every other target here satisfies. Until 2026-08-30 this line was
  # `prune -af` and had never fired only because launchd's PATH hid the docker binary;
  # repairing that PATH without replacing this would have armed it.
  #
  # Nothing docker holds is removed. Dangling images and unreferenced volumes are
  # reported: on a shared host an untagged image is another user's build (see
  # `_cc_dj_docker_report_dangling`), and a 64-hex volume name cannot establish that
  # docker, rather than an operator, chose it (see
  # `_cc_dj_docker_report_dead_anon_volumes`).
  if ! command -v docker >/dev/null 2>&1; then
    _cc_dj_skip "docker cleanup (docker not found)"
  elif ! docker info >/dev/null 2>&1; then
    _cc_dj_skip "docker (daemon unreachable)"
  else
    _cc_dj_clean_target "docker dangling images (report only)" _cc_dj_docker_report_dangling
    # The volume report needs python3, which macOS does not ship without Command Line
    # Tools. Declared here rather than left to fail inside the target: a missing
    # interpreter makes it exit 127, and `_cc_dj_clean_target` counts a failed command as
    # one that ran - so the summary would report `skipped=0` for a run whose volume
    # inventory never happened. That is the shape of false success this change exists to
    # remove, so the dependency is named and counted.
    if command -v python3 >/dev/null 2>&1; then
      _cc_dj_clean_target "docker unreferenced volumes (report only)" \
        _cc_dj_docker_report_dead_anon_volumes
    else
      _cc_dj_skip "docker unreferenced volumes report (python3 not found)"
    fi
    # The one prune verb here, and it reaches build cache only. BuildKit never prunes a
    # record a running build holds, and until=168h keeps anything used within a week, so
    # a CI build keeps its cache without the runner-drain proof this replaced - which no
    # producer ever issued, behind a runner-name gate the always-up runners never cleared.
    _cc_dj_clean_target "docker builder cache unused 168h+" \
      docker builder prune --force --filter until=168h
  fi

  # Chrome's signing clones are exact-name, rebuildable directories. The helper
  # fails closed when lsof is unavailable and rechecks each clone immediately
  # before removal. `--clean` is the only automatic deletion path.
  _cc_dj_chrome_clones clean
  # Inventory only: what the builder prune above left, and the volumes nothing removes.
  _cc_dj_orbstack_report

  # After every other target, so the space they freed can spare the module cache.
  _cc_dj_go_modcache

  # -- TM snapshot thinning (only when below threshold) ----------------------
  free_after="$(_cc_dj_free_pct)"
  if [ "$free_after" -lt "$CC_DJ_DISK_MIN_PCT" ]; then
    local snapshots
    snapshots="$(_cc_dj_tm_snapshots)"
    if [ -n "$snapshots" ]; then
      _cc_dj_log "clean: disk still below threshold (${free_after}% < ${CC_DJ_DISK_MIN_PCT}%), thinning TM snapshots"
      local df_before df_after
      local vol="${CC_DJ_VOLUME:-/System/Volumes/Data}"
      [ -d "$vol" ] || vol="/"
      df_before="$(df -P "$vol" | awk 'NR==2{print $4}')"
      while IFS= read -r date_token; do
        _cc_dj_log "clean: deleting TM snapshot ${date_token}"
        tmutil deletelocalsnapshots "$date_token"
      done <<< "$snapshots"
      df_after="$(df -P "$vol" | awk 'NR==2{print $4}')"
      local freed_blocks=$(( df_after - df_before ))
      _cc_dj_log "clean: TM thinning done freed_blocks=${freed_blocks}"
    else
      _cc_dj_log "clean: no TM snapshots to thin"
    fi
  else
    _cc_dj_log "clean: disk free=${free_after}% >= threshold — skipping TM snapshot thinning"
  fi

  free_after="$(_cc_dj_free_pct)"
  # The counts are on this line because their absence is what let five dead targets run
  # weekly for weeks: a clean that skipped most of its work and one that did all of it
  # both ended on "clean: finished - disk free=16%".
  if [ "$CC_DJ_SKIPPED" -gt 0 ]; then
    _cc_dj_log "clean: finished — disk free=${free_after}% — ran=${CC_DJ_RAN} SKIPPED=${CC_DJ_SKIPPED} (a skipped target cleaned nothing)"
  else
    _cc_dj_log "clean: finished — disk free=${free_after}% — ran=${CC_DJ_RAN} skipped=0"
  fi
}

# ---------------------------------------------------------------------------
# Entry point (only when executed, not sourced)
# ---------------------------------------------------------------------------
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    --check)
      _cc_dj_check
      ;;
    --clean)
      _cc_dj_clean
      ;;
    --retention)
      _cc_dj_retention
      ;;
    --retention-report)
      _cc_dj_retention --report
      ;;
    -h|--help)
      _cc_dj_usage
      exit 0
      ;;
    *)
      _cc_dj_usage >&2
      exit 1
      ;;
  esac
fi
