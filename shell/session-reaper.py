#!/usr/bin/env python3
"""Reap finished interactive Claude Code sessions that run in tmux.

A session is reaped only when every gate holds: idle long enough, no background work, done
(a SESSION-DONE line or every claimed issue closed), its worktrees clean and pushed, not
waiting on a person, and not protected. Reaping types /exit at a verified empty prompt
(Stay if the background-task menu appears), kills the tmux session once claude has exited,
then verifies the process tree, tmux session, session file and worktree locks are gone.

Report-only unless the config sets APPLY=1 or --apply is passed.

Oracle gate (stima-api #7001): a claimed issue whose `delivery_state.py N --brief` says the step is not the session's
no longer keeps an idle session: reason `oracle:not-mine`, `would-close` in the report under ORACLE_NOT_MINE=shadow,
a real close under ORACLE_NOT_MINE=apply (the default, stima-api#12453). Not the session's means one of two oracle shapes, and nothing
else: a stop the session already reported (`  stop: <reason> (reported)`, with a `wake:` line) while the issue has no
pending or due check-by; or a wait whose check-by the session posted itself (the `--json` claimant is this session and
the check-by comment is newer than its newest claim) and that is still ahead. A reply that names `BLOCKED:#N` or asks
the person a question (done_question()) never ends a claim this way. Spot-check: the report row names each
claim and its waker; compare with `--brief` of the same issue.

A not-mine close never releases the claim: its issue comment (notmine_comment) has no `Released by` first line, so the
claim stays on this session and the stranded-step dispatcher can `claude --resume` it, with its context, at the
check-by or wake. The release comment of stima-api #7000 is for a session closed as finished, not for one whose step
is merely someone else's for now; the not-mine comment carries its own marker (`session-reaper-notmine:<sid>:<pid>`),
so the finished comment and its release still come when the resumed session is closed as finished.

Shadow verdict (#6477): a kept session that a person would also call finished gets the outcome
`would-close` in the report. It is never acted on: reap() runs only for a session with no keep reason.

stima-api#11279: /rename and /remote-control no longer move the idle clock or void SESSION-DONE (quiet_since); the
bare shell of an `exiting` record whose comment never confirms is closed; a slow oracle stops at
ORACLE_DEADLINE_SECONDS; background `loop #N` sessions have their own path (BG_STOP); every round reports each close
path's mode and candidates, and alerts when finished sessions stay alive or a shadow path keeps finding candidates.

stima-api#12453: DONE_RELEASE (off | shadow | apply, default apply; DONE_RELEASE_MINUTES, default 30). A candidate is
an interactive session that meets every one of these (done_release_keeps(), done_release_held()):
  1. idle at least DONE_RELEASE_MINUTES, its newest reply written after its last prompt and ending on a `SESSION-DONE:`
     line (`SESSION-STATE: IDLE_NO_WORK` is not one), with no `BLOCKED:#N` in it, and its transcript on disk;
  2. not a name the floor, NEVER_CLOSE or PROTECT holds (decide() keeps one on every path: `protected`, and
     `never-close:<name>` for a NEVER_CLOSE or floor name, stima-api#12453 Q3);
  3. kept only by `idle:`, `check-by-open` or `waiting-keyword` (a `waiting` keep, a question on the pane or a
     keyword outside the SESSION-DONE line, always keeps it), and no line of the reply outside the SESSION-DONE line
     and outside a code fence ends on `?` or `？` once trailing markdown is stripped (`question:`);
  4. every branch claim's card reads closed, released or none (open or unknown keeps it);
  5. its cwd, when not a worktree it owns, has no uncommitted, unpushed or unchecked work;
  6. for `waiting-keyword`, the reply names at least one `#N`, each reads closed or merged in this run's issue reads
     (a number not read this run keeps it: no new read), and no pull request is open or unknown on its branches or
     among the open ones the named numbers find;
  7. every card it holds by comment read to the end with no UNKNOWN (a failed or incomplete search, an unreadable
     oracle, the HELD_LOOKUPS cap), no owed or unknown step, each OPEN one proven this session's own wait on a
     check-by still ahead with no due check beside it (ORACLE_NOT_MINE's judgement, stima-api#12383, applied to the
     OPEN cards in every DONE_RELEASE mode; a due check is an owed step, `owed-step:#N`), and each CLEAR one ended by
     the judgement the conf's ORACLE_NOT_MINE gives it, as decide() itself judges it past IDLE_MINUTES.
Shadow evaluates exactly what apply runs and records it; apply closes, and the held cards get a not-mine comment, never
a release, so the dispatcher resumes the session at its check-by. Under shadow its clean rounds are counted and reported,
and only a pull request promotes it (PR_ONLY_SOURCES). The names `anyfast*`, `infra` and `relay-sop-*` are never closed by any path
and their no-agent tmux sessions never make their cards dead claims (NAME_FLOOR, stima-api#12289). sessions.json carries
a `done_held` list of the sessions alive past their SESSION-DONE (done_held_rows()).
"""

import argparse
import calendar
import faulthandler
import fcntl
import fnmatch
import glob
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
CONFIG = HOME / ".cc-reaper" / "session-reaper.conf"
DEFAULTS = {
    "APPLY": "0",
    "IDLE_MINUTES": "60",
    "PROTECT": "",  # space-separated fnmatch patterns over the tmux and session names
    "REPOS": "",  # space-separated repository roots; empty: every git repo in ~/GitHub
    "CLOSED_LOG": "~/handoffs/closed-sessions.md",
    "REPORT": "~/.cc-reaper/state/session-reaper-report.md",
    "TRACKING_ISSUE": "",  # owner/repo#N that receives verification failures
    "JANITOR": "~/.cc-reaper/worktree-janitor.sh",
    "WAITING_EXTRA": "",  # extra regex alternatives that mean "waiting on a person"
    "SUBAGENT_QUIET_MINUTES": "30",  # a subagent or workflow transcript written this recently is still running
    "PROMPT_RE": r"\(y/n\)|do you want to proceed|waiting for input|NEEDS_HUMAN",  # on screen: asks a person
    "HANDOFF_ROOT": "",  # a path under it named in the last message must exist; empty: off
    "REAPED_DIR": "~/.cc-reaper/state/reaped",  # one record per reaped tmux name, written before /exit
    "IDLE_LIST_HOURS": "0",  # list idle/shell sessions with no claimed issue idle this long; 0: off
    "IDLE_LIST_FILE": "~/.cc-reaper/state/idle-sessions.md",  # rewritten every sweep with that list
    "CHECKBY_ORACLE": "/Users/stimaclaw/GitHub/stima-api/scripts/ci/delivery_state.py",  # --json: pending_check_by, due_check
    "CHECKBY_REPO": "theQuert/stima-api",  # the only repo the oracle reads; a claim elsewhere is UNKNOWN (kept)
    "ORACLE_ROOT": "/Users/stimaclaw/GitHub/stima-api",  # checkout whose `scripts/ci/delivery_state.py N --brief` judges an idle session's open claims
    "ORACLE_CACHE_DIR": "~/.cc-reaper/state/oracle-brief",  # one brief per issue, reused for ORACLE_CACHE_MINUTES (GitHub REST budget)
    # Longer than the 30-minute launchd interval, so a brief read by one run serves the next (stima-api#7904: at 10 the
    # cache never outlived a run). A session about to close re-reads its claims fresh first (confirm_close()).
    "ORACLE_CACHE_MINUTES": "45",
    "JUDGE_TIMEOUT_SECONDS": "120",  # one session's judgement; past it the session is KEEP judge-timeout (cc-reaper#173)
    "ORACLE_TIMEOUT_SECONDS": "60",  # one --brief read; 30 s timed out under load with 8 parallel reads (stima-api #7061)
    # fnmatch over tmux/session names, case-insensitive: never closed by any path (decide() keeps it as
    # `never-close:<name>`, stima-api#12453 Q3) and never `would-close`
    "NEVER_CLOSE": "uiux* homepage*",
    "DISPATCH_FILE": "~/.claude/state/dispatcher-routes.json",  # dispatcher routes a card to a live session; empty: off
    "DISPATCH_KEEP_MINUTES": "30",  # a route younger than this keeps the session it names (`routed:#N`)
    "IDLE_LIST_EXCLUDE": "",
    # EL-T2512: a session whose newest assistant text, written after its last prompt, says SESSION-DONE or
    # `SESSION-STATE: IDLE_NO_WORK` waits DONE_GRACE_MINUTES instead of IDLE_MINUTES; every other gate still holds.
    # `shadow` reports `would-close: done grace (shadow)` and closes nothing; `apply` uses it; `off` neither.
    "DONE_GRACE": "off",
    "DONE_GRACE_MINUTES": "5",
    # stima-api#12453: a session whose newest reply ends on `SESSION-DONE:` and that has been idle DONE_RELEASE_MINUTES
    # closes although `check-by-open` (each open held card proven its own wait) or a `waiting-keyword` whose named
    # issues read closed or merged with no open pull request keeps it, once nothing of its own is open or unknown (the
    # module docstring lists every condition; a `waiting` keep always keeps). The card it holds by comment is
    # commented not-mine and never released, so the dispatcher resumes the session at its check-by. `shadow` reports
    # `would-close: done release (shadow)`; `apply` (the default) closes; `off` neither. Promoted to `apply` by a pull
    # request only.
    "DONE_RELEASE": "apply",
    "DONE_RELEASE_MINUTES": "30",
    # Space- or comma-separated pids: a session whose process tree holds one is kept (`never-kill:<pid>`) and its
    # pane is never killed. The environment variable of the same name wins over this value.
    "CC_NEVER_KILL_PIDS": "70987 4565",
    # stima-api #7001: a claimed issue whose oracle brief says the step is not this session's (a stop it reported, or a
    # wait on a check-by it posted itself; module docstring) does not keep an idle session. `shadow` reports `would-close: oracle:not-mine`
    # and closes nothing; `apply` (the default, stima-api#12453) closes; `off` neither.
    "ORACLE_NOT_MINE": "apply",
    # stima-api #7061: where the lock, sessions.json and the shadow round counter live; empty: ~/.cc-reaper/state.
    "STATE_DIR": "",
    # `on`: every sweep judges each session with session_state.py (WORKING, PUSH, WAITING_PERSON, DONE, UNKNOWN), writes
    # sessions.json and lets decide() read it; `off`: neither (the reaper then decides as before #7061).
    "SESSION_STATE": "on",
    # `apply`: a session the state calls DONE, kept only by STATE_SOFT reasons and passing every existing gate
    # (state_gates()), closes (the default, stima-api#12453); `shadow`: a `would-close: state DONE` row only; `off`: neither.
    # Its own column and counter.
    "STATE_DONE": "apply",
    # Clean shadow rounds in a row (each evaluated without error, at least 3 distinct sessions over the streak, 25+ min
    # apart, counted only on the live config at APPLY=1) after which the sweep writes `<FLAG>=apply` for that one source
    # (STATE_DONE, DONE_GRACE, BARE_TMUX, BG_STOP) into the live policy, with a line in the report. ORACLE_NOT_MINE is
    # counted the same way but promoted by a pull request only (stima-api#12383).
    "SHADOW_CLEAN_ROUNDS": "5",
    # stima-api#7106: `on`: at APPLY, a session whose newest reply (written after its last prompt) ends on a bare
    # SESSION-DONE line (said_done) gets `claude-task-done` (session=<id>, at=<UTC>) in its scratchpads (<SCRATCH_ROOT>/*/<id>) and in
    # <JOBS_DIR>/<first 8 of id> when they exist; reclaim-byproducts.sh then reaps them once nothing holds them.
    "DONE_MARKER": "on",
    "SCRATCH_ROOT": "",  # empty: /tmp/claude-<uid>
    "JOBS_DIR": "~/.claude/jobs",
    # stima-api#7527: a claim whose claimant's name and id match no live tmux session and no live sessions.json entry, and
    # that is silent for DEAD_CLAIMS_HOURS, gets one `Released by` comment. `apply`: post (when the run applies);
    # `shadow`: list what it would post in the report; `off`: neither. At most DEAD_CLAIMS_MAX posts a run.
    "DEAD_CLAIMS": "apply",
    "DEAD_CLAIMS_HOURS": "6",
    "DEAD_CLAIMS_MAX": "40",
    "DEAD_CLAIMS_CACHE": "~/.cc-reaper/state/dead-claims-cache.json",  # issue -> claimant, kept while its updated_at holds
    # stima-api#8959: a tmux session no claude runs in, whose every pane is an idle shell with no child process, that no
    # client is attached to and whose windows have been quiet BARE_TMUX_HOURS, is killed. `apply` (when the run
    # applies), `shadow` (report only, the default until its rounds are clean) or `off`. PROTECT and NEVER_CLOSE names
    # and a pane holding a CC_NEVER_KILL_PIDS pid are never touched.
    "BARE_TMUX": "shadow",
    "BARE_TMUX_HOURS": "6",
    # stima-api#11279: seconds from the start of a run after which no oracle read (`delivery_state.py --json` / `--brief`)
    # starts, and to which each read's own timeout is cut. A read that cannot run is unread: its session is kept. 0: off.
    # Nine rounds hit `Timeout (0:20:00)` inside _fetch_oracle_json at load 27-50: 60 s per read, unbounded per round.
    "ORACLE_DEADLINE_SECONDS": "900",
    # one --json read of a card. The oracle reads the comment pages in turn and GitHub caps an issue at 2,500 comments
    # (25 pages): measured 75.8 s at 2,468 comments and 63.8 s at 1,703 on a loaded host (stima-api #13464). At 60 s a
    # session a long card names read "cannot say" every round and was never closed.
    "ORACLE_JSON_TIMEOUT_SECONDS": "150",
    # stima-api#11279 alerts (alert(): a notification, a TRACKING_ISSUE comment, a log line and a report section), each
    # sent again at most every ALERT_REPEAT_HOURS while it holds: a session alive DONE_ALERT_HOURS after its own
    # SESSION-DONE with every claim closed; 2 rounds in a row in which the acting paths had candidates and closed
    # none; a shadow path with candidates 2 rounds in a row (it reports, it does not act).
    "DONE_ALERT_HOURS": "2",
    "ALERT_REPEAT_HOURS": "6",
    # stima-api#11279: background (`kind:bg`) sessions the daemon keeps alive. `shadow` lists `would stop`, `apply` runs
    # `claude stop <short>` (the transcript stays; never a signal), `off` neither. Only a worker of the daemon roster
    # whose pid and start time match ps, whose name matches BG_STOP_NAMES (comma-separated fnmatch) and none of
    # BG_STOP_NEVER, PROTECT or NEVER_CLOSE, that no `claude attach` holds and that is not pinned, and whose job state is
    # done or failed, or blocked on a usage limit, with nothing in flight (no background task, no queued prompt, tempo not
    # active) and an idle session file. A `working` job, or one with a queued prompt and no task whose transcript has
    # not changed for BG_IDLE_WORKING_MINUTES, is stopped only by BG_IDLE_WORKING below. At most BG_STOP_MAX a round.
    # Anything unreadable stops nothing.
    "BG_STOP": "shadow",
    # the stranded-step dispatcher's own names: PREFIX `loop #` and HELPERS (skills hooks/stranded-step-dispatcher.py)
    "BG_STOP_NAMES": "loop #*,hannah-pending *,ci-route *,tracker-*,cve-triage *,incident-sre *",
    "BG_STOP_NEVER": "release-owner*",
    # stima-api#12453: names judged by BG_IDLE_WORKING alone (comma-separated fnmatch), never stopped for done, failed or a
    # usage-limit block: a `mac-card #N` session is `done` and idle between turns while it waits for CI or a merge
    "BG_IDLE_WORKING_NAMES": "mac-card *",
    "BG_STOP_MAX": "10",
    # stima-api#13464: a `working` worker (same allowlist, never-list and gates as above, so a job with something in
    # flight or a busy session file is already kept) with no process under it and no turn in its transcript for
    # BG_IDLE_WORKING_MINUTES is waiting on nothing: 4 such workers held 1.15 GiB. `shadow` lists `would stop ... idle
    # working` and stops nothing, `apply` stops it like BG_STOP does (and only while BG_STOP is apply), `off` neither.
    # Its own mode, never counted toward BG_STOP's promotion. stima-api#14027: `apply` since 2026-12-20, after seven clean shadow
    # rounds over three sessions with the turn reading of #224.
    "BG_IDLE_WORKING": "apply",
    "BG_IDLE_WORKING_MINUTES": "60",
    # stima-api#14336: a long-lived session grows (31 days: 3,763 MB, 2,539 MB of it compressed, which `ps` rss does not count),
    # and the grown memory lands in swap. An interactive session idle MEM_RECYCLE_IDLE_MINUTES whose claude process
    # holds MEM_RECYCLE_MIN_MB or more (`footprint`, compressed pages included) and that no keep reason other than
    # MEM_RECYCLE_SOFT holds is closed like the idle close and started again in a tmux session of the same name and
    # directory with `claude --resume <id>`: its context comes back in a fresh process. `shadow` (the default) lists the
    # candidates and recycles nothing, `apply` recycles at most MEM_RECYCLE_MAX a round, largest first, `off` neither.
    # Promoted to `apply` by a pull request only.
    "MEM_RECYCLE": "shadow",
    "MEM_RECYCLE_MIN_MB": "2048",
    "MEM_RECYCLE_IDLE_MINUTES": "30",
    "MEM_RECYCLE_MAX": "1",
    # stima-api#12322: a tmux session is `no-agent` only when every pane is certainly empty (dead, or bare shells and
    # `sleep` alone: _pane_empty()), whatever its name. Its first sighting is a row in NO_AGENT_STATE (empty: STATE_DIR/
    # no-agent-sessions.tsv); NO_AGENT_GRACE_HOURS later its claims go through the dead-claim release with a comment
    # naming the session, its last handoff on the card, the `claude --resume` line of a NO_AGENT_PAUSE_FILES row
    # (glob) and a branch with unpushed work; a Helmway card never. `shadow`: one report line (default; it never promotes);
    # `apply`: release (when the run applies and DEAD_CLAIMS=apply); `off`: neither. NO_AGENT_NEVER (fnmatch) is never
    # released. Nothing is typed into a pane and no tmux session, worktree or branch is removed.
    "NO_AGENT_RELEASE": "shadow",
    "NO_AGENT_GRACE_HOURS": "6",
    "NO_AGENT_STATE": "",
    "NO_AGENT_PAUSE_FILES": "~/stima-ops-evidence/mac-load/paused-*.tsv",
    "NO_AGENT_NEVER": "*helmway*",
}
BARE_SHELLS = {"zsh", "bash", "sh", "fish", "-zsh", "-bash", "-sh", "login"}
# stima-api#12453: a pane whose own process is `sleep N` is a placeholder left where a session was stopped (the Mac-load pause of
# 2026-12-05 parked five panes on `sleep 2147483647`; none was ever a candidate, so they stayed three days). It runs nothing and
# holds nothing: bare, like an idle shell. A shell that runs `sleep` is not this: its pane pid is the shell, with a descendant.
PLACEHOLDER_RE = re.compile(r"sleep \d+")
STATUS_SESSION_RE = re.compile(r"^\s*session:\s*`?([^`\s]+)`?\s*$", re.I)
SESSIONS_DIR = HOME / ".claude" / "sessions"
PROJECTS_DIR = HOME / ".claude" / "projects"
MARKER = "claude-task-worktree"
TAIL_BYTES = 4 << 20
EXIT_WAIT_SECONDS = 20
DONE_RE = re.compile(r"(?m)^\W*SESSION-DONE:\s*(.+)$")
STATE_IDLE_RE = re.compile(r"(?m)^\W*SESSION-STATE:\s*IDLE_NO_WORK\b")
# The done-grace marker (EL-T2512) is stricter than DONE_RE: a bare LAST line of the reply, not
# quoted, listed, back-ticked or inside a code fence, so a reply that explains the rule does not shorten the wait.
GRACE_RE = re.compile(r"^\s*(?:SESSION-DONE:\s*\S|SESSION-STATE:\s*IDLE_NO_WORK\b)")
# EL-T2520: a reply that ends on an alarm. Closable under the grace only with no open PR, no owed step and nothing
# unpushed; otherwise it is a FALSE_WAITING row (report-only), so the continue path can fire.
WAIT_RE = re.compile(r"^\s*SESSION-STATE:\s*WAITING_UNTIL=(\d{4}-\d\d-\d\dT\d\d:\d\d)(?::\d\d)?Z?(?!\S)")
FALSE_WAITING = ("open-pr", "owed-step:", "unpushed:", "uncommitted:", "issue-unknown:", "alarm-passed",
                 "named-claim:", "child-process")
DONE_PHRASE_RE = re.compile(r"這個主題(已經)?結束|may be closed", re.I)
WAITING_RE = re.compile(
    r"production-authorization|authoriz|approv|授權|批准|等你|你決定|請確認", re.I
)
# A close line that is not SESSION-DONE: the session says it has no scope left (#6477).
# DONE / IDLE-no-scope are the self-labels, so only their exact case counts: "Done with step 1" is progress.
CLOSE_LINE_RE = re.compile(r"(?i:no open scope|reaper can close|safe to close)|(?m:^\W*(?:DONE|IDLE-no-scope)\b)")
BLOCKED_RE = re.compile(r"BLOCKED:#(\d{3,6})")
NAMED_RE = re.compile(r"(?<![\w/])#(\d{3,6})\b")
SOFT_KEEP = ("claim-unknown", "waiting")  # `waiting-keyword` also starts with `waiting`
ISSUE_FALLBACKS = 6  # single `gh issue view` calls a run may make after a batch failed
# The number starts the branch or follows a `/`. A hyphen does not start it (stima-api #7061 review): `canary-main-1031`,
# `chore/uiux-sync-1026` and `uiux-accept-1029` name no issue, and `claude/prompt-size-403-4389` is not #403.
ISSUE_RE = re.compile(r"(?:^|/)(\d{3,6})(?:-|$)")
# The shape new-task-worktree.sh makes, `claude-7001-p0sla-marker`: the number follows the branch's one leading word
# (stima-api #7001). It names an issue only on a CHECKBY_REPO worktree, through branch_issue(), cfg CHECKBY_REPO: on a skills or cc-reaper
# tree the number is still a stima-api issue, so it is nobody's claim there (a claim of a number the repo has no issue
# for leaves the record exiting after the close, #148 review).
WORD_ISSUE_RE = re.compile(r"^[a-z]+-(\d{3,6})(?:-|$)")
PATH_RE = re.compile(r"(?:~|/)[\w./@+-]+")
# Keep reasons added after the first 48 h of live reaping: a row kept only by these is one the
# earlier gates would have reaped, which is what the report-only comparison looks for.
NEW_GATES = ("subagent-active", "handoff-")
BACKGROUND_ONLY = {"status:shell", "shell-child"}
MENU_TEXT = "Exit and stop tasks"
DIALOG_TEXT = ("Enter to confirm", "Esc to cancel")


def load_config(path):
    cfg = dict(DEFAULTS)
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return cfg


def run(cmd, timeout=30, cwd=None):
    """(rc, stdout). On a timeout the whole process group is killed: subprocess.run() alone waits for the pipes a
    grandchild still holds, which is how one stuck `gh` cost a round its whole budget (cc-reaper#173)."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd,
                             start_new_session=True)
    except OSError:
        return 1, ""
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        try:
            p.communicate(timeout=5)
        except Exception:
            pass
        return 1, ""
    except OSError:
        return 1, ""



# ---------- processes ----------

def ps_table():
    """{pid: (ppid, lstart, command)}; lstart in UTC, the form session files record."""
    env = dict(os.environ, LC_ALL="C", TZ="UTC")
    out = subprocess.run(  # a timeout raises: an empty table would read as every session gone
        ["ps", "-A", "-o", "pid=,ppid=,lstart=,command="], capture_output=True, text=True, env=env, timeout=60
    ).stdout
    table = {}
    for line in out.splitlines():
        f = line.split(None, 7)
        if len(f) >= 7:
            table[int(f[0])] = (int(f[1]), " ".join(f[2:7]), f[7] if len(f) > 7 else "")
    return table


def descendants(table, root):
    kids, todo = [], [root]
    while todo:
        p = todo.pop()
        for pid, (ppid, start, _) in table.items():
            if ppid == p:
                kids.append((pid, start))
                todo.append(pid)
    return kids


def is_ancestor(table, anc, pid):
    seen = set()
    while pid in table and pid not in seen and pid > 1:
        if pid == anc:
            return True
        seen.add(pid)
        pid = table[pid][0]
    return False


def never_kill_pids(cfg):
    """The never-kill pids: CC_NEVER_KILL_PIDS from the environment when it is set, else from the config (default
    "70987 4565"). A token that is not an ASCII pid is reported on stderr, never silently dropped."""
    raw = os.environ.get("CC_NEVER_KILL_PIDS", cfg.get("CC_NEVER_KILL_PIDS", ""))
    toks = [x for x in re.split(r"[\s,]+", raw or "") if x]
    bad = [x for x in toks if not re.fullmatch(r"[0-9]+", x)]
    if bad:
        print(f"session-reaper: CC_NEVER_KILL_PIDS: not a pid, ignored: {' '.join(bad)}", file=sys.stderr)
    return {int(x) for x in toks if x not in bad}


def session_tree(table, pane_pid, pid):
    """Every pid a close could end: the pane's process and all below it, the chain from claude up to the pane, and
    claude's own descendants (when the pane no longer holds it)."""
    tree = {pane_pid, pid}
    tree.update(p for p, _ in descendants(table, pane_pid))
    tree.update(p for p, _ in descendants(table, pid))
    seen, p = set(), pid
    while p in table and p not in seen and p > 1 and p != pane_pid:
        seen.add(p)
        tree.add(p)
        p = table[p][0]
    return tree


def never_kill_hit(table, pane_pid, pid, cfg):
    return sorted(session_tree(table, pane_pid, pid) & never_kill_pids(cfg))


def survivors(table, snapshot):
    return [(pid, start) for pid, start in snapshot if pid in table and table[pid][1] == start]


# ---------- tmux ----------

def tmux(*args):
    return run(["tmux", *args], timeout=10)


def pane_exists(pane):
    # `display -t <missing pane>` exits 0 with empty output, so ask for the id and compare.
    rc, out = tmux("display", "-p", "-t", pane, "#{pane_id}")
    return rc == 0 and out.strip() == pane


def pane_state(pane):
    rc, out = tmux("display", "-p", "-t", pane, "#{pane_id}\t#{session_name}\t#{session_id}\t"
                   "#{pane_pid}\t#{cursor_x}\t#{cursor_y}\t#{window_panes}\t#{session_windows}")
    fields = out.rstrip("\n").split("\t")
    if rc or len(fields) != 8 or fields[0] != pane:
        return None
    _, name, sid, pane_pid, cx, cy, panes, windows = fields
    rc, screen = tmux("capture-pane", "-p", "-t", pane)
    return {"session": name, "session_id": sid, "pane_pid": int(pane_pid), "cx": int(cx),
            "cy": int(cy), "alone": panes == "1" and windows == "1", "screen": screen}


def cursor_line(state):
    lines = state["screen"].split("\n")
    # The prompt glyph is followed by a no-break space.
    return lines[state["cy"]].replace("\xa0", " ").rstrip() if state["cy"] < len(lines) else ""


def foreground(pid):
    """claude owns its terminal: not stopped, and in the tty's foreground process group."""
    rc, stat = run(["ps", "-o", "stat=", "-p", str(pid)])
    return rc == 0 and "+" in stat and "T" not in stat


def vim_mode():
    try:
        return json.loads((HOME / ".claude.json").read_text()).get("editorMode") == "vim"
    except (OSError, ValueError):
        return False


def empty_prompt(state):
    """The cursor sits right after an empty `❯ ` and no dialog or menu is on screen."""
    if any(t in state["screen"] for t in DIALOG_TEXT + (MENU_TEXT,)):
        return False
    return cursor_line(state).startswith("❯") and state["cx"] == 2


# ---------- git ----------

def repo_roots(cfg):
    if cfg["REPOS"]:
        return [Path(os.path.expanduser(r)) for r in cfg["REPOS"].split()]
    return [p.parent for p in sorted((HOME / "GitHub").glob("*/.git")) if p.is_dir()]


def worktrees(cfg):
    out = []
    for repo in repo_roots(cfg):
        for gd in sorted((repo / ".git" / "worktrees").glob("*")):
            try:
                path = Path((gd / "gitdir").read_text().strip()).parent
            except OSError:
                continue
            head = (gd / "HEAD").read_text().strip() if (gd / "HEAD").exists() else ""
            marker = (gd / MARKER).read_text().strip() if (gd / MARKER).exists() else ""
            out.append({"repo": repo, "path": path, "gitdir": gd, "marker": marker,
                        "branch": head.removeprefix("ref: refs/heads/")})
    return out


RUN_START = time.monotonic()
WT_BUDGET = 900  # seconds of a run that may go to worktree git checks; the launchd interval is 1800
# #6477, 2026-10-29: past WT_BUDGET a run still judged every session (gh, tmux, claude agents at about 30 s each
# at load 120), ran past an hour, and wrote no report from 05:39 to 12:40 TPE. Past RUN_BUDGET the remaining sessions
# are kept unjudged (fail-closed: nothing is reaped) so the run ends and the report is written.
RUN_BUDGET = float(os.environ.get("REAPER_RUN_BUDGET", "1200"))
# stima-api#11279: gather() had no bound of its own. The launchd job runs at ProcessType Background, where at load 95
# 0.25 s of CPU took 79 s (a terminal: 1.9 s) and a `ps` 2-14 s (0.07 s), so a gather of 72 s in a terminal outlasted
# RUN_BUDGET+300 and no round reached sessions.json or the shadow counter. Past GATHER_BUDGET gather() starts no
# further session (each is listed unjudged, `gather-budget`) and a transcript scan stops where it is, keeping its
# progress for the next run.
GATHER_BUDGET = float(os.environ.get("REAPER_GATHER_BUDGET", "300"))
IN_REAP = False


def budget_left():
    """Seconds of RUN_BUDGET this run has left (negative once the run deadline fired: RUN_BUDGET is then -1)."""
    return RUN_BUDGET - (time.monotonic() - RUN_START)


def gather_expired():
    return time.monotonic() - RUN_START > GATHER_BUDGET
_wt_seen = {}


def worktree_state(wt, cfg):
    """Problems that keep the worktree's owner alive: uncommitted or unpushed work. Once per path per run, and
    within WT_BUDGET: a run at load 130 called `worktree-janitor.sh --landed` (up to 120 s each) for the same
    worktrees once per session and twice per verdict, ran for 4 h, and left the report 4 h stale (EL-GATEWAY-0852).
    A worktree checked past the budget keeps its owner, so the run ends and the report is written."""
    key = str(wt["path"])
    if key not in _wt_seen:
        _wt_seen[key] = (["unchecked:" + wt["path"].name] if time.monotonic() - RUN_START > WT_BUDGET
                         else _worktree_state(wt, cfg))
    return list(_wt_seen[key])


def _worktree_state(wt, cfg):
    if not wt["path"].exists():
        return []
    problems = []
    rc, out = run(["git", "-C", str(wt["path"]), "status", "--porcelain"])
    if rc or out.strip():
        problems.append(f"uncommitted:{wt['path'].name}")
    rc, out = run(["git", "-C", str(wt["path"]), "rev-list", "--count", "HEAD", "--not", "--remotes"])
    if rc or out.strip() != "0":
        janitor = os.path.expanduser(cfg["JANITOR"])
        landed = os.access(janitor, os.X_OK) and run([janitor, "--landed", str(wt["path"])], 120)[0] == 0
        if not landed:
            problems.append(f"unpushed:{wt['path'].name}")
    return problems


def gh_repo(repo):
    # An empty path is no worktree. `git -C ""` reads the current directory, so the answer was whatever repository the
    # reaper happened to be started in (stima-api#12320).
    if not repo:
        return ""
    rc, url = run(["git", "-C", str(repo), "remote", "get-url", "origin"])
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url.strip())
    return m.group(1) if m else ""


def branch_issue(branch, repo, checkby):
    """The (repo, number) a worktree branch claims, or None: ISSUE_RE on any GitHub repo, WORD_ISSUE_RE only on
    `checkby` (cfg CHECKBY_REPO). `repo` is the worktree path (its origin is read only when a shape matched) or an
    `owner/name`."""
    m = ISSUE_RE.search(branch or "")
    word = None if m else WORD_ISSUE_RE.search(branch or "")
    if not m and not word:
        return None
    name = repo if REPO_RE.fullmatch(str(repo)) else gh_repo(repo)
    if not name or (word and name != checkby):
        return None
    return name, (m or word).group(1)


_issue_cache = {}
_issue_missing = set()  # (repo, number) GitHub answered with no such issue or pull request: a definite answer
_issue_tried = set()
_issue_fallbacks = [0]
ISSUE_BATCH = 50  # aliases per GraphQL request
REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")


def batch_issue_states(refs):
    """Fill `_issue_cache` with one `gh api graphql` call per repo (and 50 numbers) instead of one `gh issue view`
    per issue. At host load 100 each `gh issue view` took 30 s and more, serially, enough to spend RUN_BUDGET
    before the first session was judged (stima-api #6477). The value per number is what `gh issue view` printed:
    the state of the issue or pull request, and UNKNOWN for a number GitHub does not know (the old call failed
    there too). A call that fails or answers in a shape not understood caches nothing, so issue_state falls back
    to the single call and fails closed (UNKNOWN keeps the session)."""
    by_repo = {}
    for repo, num in refs:
        _issue_tried.add((repo, str(num)))
        if REPO_RE.fullmatch(repo or "") and str(num).isdigit() and (repo, str(num)) not in _issue_cache:
            by_repo.setdefault(repo, [])
            if str(num) not in by_repo[repo]:
                by_repo[repo].append(str(num))
    for repo, nums in by_repo.items():
        owner, name = repo.split("/")
        for i in range(0, len(nums), ISSUE_BATCH):
            chunk = nums[i:i + ISSUE_BATCH]
            fields = " ".join(f"i{n}: issueOrPullRequest(number: {n}) {{ ... on Issue {{ state }} "
                              f"... on PullRequest {{ state }} }}" for n in chunk)
            query = f"query($o: String!, $n: String!) {{ repository(owner: $o, name: $n) {{ {fields} }} }}"
            rc, out = run(["gh", "api", "graphql", "-f", "o=" + owner, "-f", "n=" + name, "-f", "query=" + query], 90)
            try:
                got = json.loads(out)["data"]["repository"]
                if not isinstance(got, dict):
                    raise ValueError("shape")  # a null repository: no access, or the call failed
            except (ValueError, TypeError, KeyError):
                continue
            for n in chunk:
                if f"i{n}" not in got:
                    continue
                v = got[f"i{n}"]
                if isinstance(v, dict) and isinstance(v.get("state"), str):
                    _issue_cache[(repo, n)] = v["state"]
                elif v is None:
                    _issue_cache[(repo, n)] = "UNKNOWN"  # GitHub has no such issue or pull request
                    _issue_missing.add((repo, n))


def issue_state(repo, num):
    key = (repo, str(num))
    if key not in _issue_cache and key not in _issue_tried:
        batch_issue_states([key])
    if key not in _issue_cache:  # the batch failed or was not understood: the old call, a few times a run
        if _issue_fallbacks[0] >= ISSUE_FALLBACKS:
            return "UNKNOWN"  # not cached: it keeps the session now, and a later call may still succeed
        _issue_fallbacks[0] += 1
        rc, out = run(["gh", "issue", "view", str(num), "-R", repo, "--json", "state", "-q", ".state"])
        _issue_cache[key] = out.strip() if rc == 0 else "UNKNOWN"
    return _issue_cache[key]


_checkby_cache = {}
_oracle_json_cache = {}


ORACLE_SKIPPED = [0]  # oracle reads this run did not start because ORACLE_DEADLINE_SECONDS had passed
ORACLE_SKIPPED_LOCK = threading.Lock()  # judge_all() reads the oracle from several threads


def oracle_deadline(cfg):
    """The monotonic time past which no oracle read starts (RUN_START + ORACLE_DEADLINE_SECONDS), or None when off."""
    try:
        limit = float(cfg.get("ORACLE_DEADLINE_SECONDS", DEFAULTS["ORACLE_DEADLINE_SECONDS"]) or 0)
    except ValueError:
        limit = float(DEFAULTS["ORACLE_DEADLINE_SECONDS"])
    return RUN_START + limit if limit > 0 else None


def oracle_timeout(cfg, per_call):
    """The timeout of one oracle read: its own, cut to the time left before oracle_deadline(); 0 when none is left (the
    read is not started: unread, so the session it was for is kept)."""
    end = oracle_deadline(cfg)
    left = per_call if end is None else min(per_call, end - time.monotonic())
    if left < 1:
        with ORACLE_SKIPPED_LOCK:
            ORACLE_SKIPPED[0] += 1
        return 0
    return left


def oracle_json_limit(cfg):
    """Seconds one --json read may take (ORACLE_JSON_TIMEOUT_SECONDS); the default when the value is not a number."""
    try:
        limit = float(cfg.get("ORACLE_JSON_TIMEOUT_SECONDS") or 0)
    except (TypeError, ValueError):
        limit = 0
    return limit if limit > 0 else float(DEFAULTS["ORACLE_JSON_TIMEOUT_SECONDS"])


def _fetch_oracle_json(repo, num, cfg):
    """One `delivery_state.py N --json` call, shared with oracle_json(); None when it cannot say or for another repo."""
    d = None
    timeout = oracle_timeout(cfg, oracle_json_limit(cfg)) if repo == cfg["CHECKBY_REPO"] else 0
    if timeout:  # another repo: the oracle would read another repo's issue with this number
        oracle = os.path.expanduser(cfg["CHECKBY_ORACLE"])
        root = os.path.dirname(os.path.dirname(os.path.dirname(oracle)))
        rc, out = run(["python3", oracle, str(num), "--json"], timeout, cwd=root)
        try:
            d = json.loads(out) if rc == 0 else None
        except ValueError:
            d = None
    _oracle_json_cache[(repo, str(num))] = d
    return d


def oracle_json(repo, num, cfg):
    """`delivery_state.py N --json` for the claim, once per run (checkby_state() fills the same cache)."""
    key = (repo, str(num))
    return _oracle_json_cache[key] if key in _oracle_json_cache else _fetch_oracle_json(repo, num, cfg)


def checkby_state(repo, num, cfg):
    """OPEN when the repo's oracle reports a pending check-by or a due check; UNKNOWN when it cannot say."""
    key = (repo, num)
    if key not in _checkby_cache and repo != cfg["CHECKBY_REPO"]:
        _checkby_cache[key] = "UNKNOWN"  # the oracle would read another repo's issue with this number
    if key not in _checkby_cache:
        d = _fetch_oracle_json(repo, num, cfg)
        try:
            if d is None:
                raise ValueError("unread")
            if isinstance(d, dict) and d.get("state") == "closed":
                d = dict(d, pending_check_by="", due_check="")  # a closed issue's payload has neither key
            pending, due = d["pending_check_by"], d["due_check"]
            if not isinstance(pending, str) or not isinstance(due, str):
                raise ValueError("shape")
            state = "OPEN" if pending or due else "CLEAR"
        except (ValueError, TypeError, KeyError):
            state = "UNKNOWN"
        _checkby_cache[key] = state
    return _checkby_cache[key]


_brief_cache = {}
_fresh_this_run = set()  # (repo, num) keys whose brief was read from the oracle in this run: taken as is, never read twice


def _read_brief(repo, num, cfg, now):
    """One `delivery_state.py N --brief` run; the brief is cached on disk and in memory, None when the oracle cannot say."""
    key = (repo, str(num))
    cache = Path(os.path.expanduser(cfg["ORACLE_CACHE_DIR"])) / f"{repo.replace('/', '_')}-{num}.json"
    root = os.path.expanduser(cfg["ORACLE_ROOT"])
    timeout = oracle_timeout(cfg, float(cfg["ORACLE_TIMEOUT_SECONDS"]))
    rc, out = run(["python3", "scripts/ci/delivery_state.py", str(num), "--brief", "--repo", repo], timeout,
                  cwd=root) if timeout else (1, "")
    brief = out if rc == 0 and out.startswith("delivery #") else None
    if brief is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"at": now, "brief": brief}))
        except OSError:
            pass
    _brief_cache[key] = brief
    _fresh_this_run.add(key)
    return brief


def oracle_brief(repo, num, cfg, now):
    """`delivery_state.py N --brief` for the claim, cached on disk for ORACLE_CACHE_MINUTES; None when it cannot say."""
    if repo != cfg["CHECKBY_REPO"]:
        return None  # the oracle would read another repo's issue with this number
    key = (repo, str(num))
    if key in _brief_cache:
        return _brief_cache[key]
    cache = Path(os.path.expanduser(cfg["ORACLE_CACHE_DIR"])) / f"{repo.replace('/', '_')}-{num}.json"
    ttl = float(cfg["ORACLE_CACHE_MINUTES"]) * 60
    try:
        d = json.loads(cache.read_text())
        if 0 <= now - d["at"] < ttl and isinstance(d["brief"], str):
            # setdefault: a fresh read that landed in memory while this thread read the disk must not be overwritten by the older
            # disk value, or a DONE could rest on it as if it were read in this run
            return _brief_cache.setdefault(key, d["brief"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return _read_brief(repo, num, cfg, now)


def fresh_brief(repo, num, cfg, now):
    """The brief read from the oracle in this run: a key already read in this run is taken as is (no second read);
    otherwise it is read now, whatever the disk or memory cache holds, and replaces both."""
    if repo != cfg["CHECKBY_REPO"]:
        return None
    if (repo, str(num)) in _fresh_this_run:
        return _brief_cache.get((repo, str(num)))
    return _read_brief(repo, num, cfg, now)


def refresh_briefs(s, cfg, now, extra=(), used=None):
    """Numbers whose brief, once read in this run, differs from the one a verdict was built on. Looks at every issue a
    verdict on `s` rests on: its claims, `extra` refs (a loop's own #N), and, for a session with no claim, the issues
    its text names (what oracle_claims() looked at). The cache outlives a run (45 minutes), so a verdict that releases
    a session may not rest on it (stima-api#7904).

    `used` maps (repo, number) to the brief that verdict used (session_state.judge()): the key is read here when no one
    read it in this run, then the brief now in memory is compared with the one used. Another session's judgement may have
    read the key between this verdict's use and now, so that a key is in `_fresh_this_run` proves nothing about `used`.
    A key whose read in this run failed (None) is changed under `used`: it supports no DONE. Without `used`
    (confirm_close(), which runs after the judging threads), a key already read in this run counts unchanged."""
    refs = list(dict.fromkeys([*(s.get("claims") or ()), *((r, str(n)) for r, n in extra),
                               # a close resting on a held card's ended step (held_gate()), stima-api#12205 review I2
                               *((cfg["CHECKBY_REPO"], str(n)) for n in s.get("held_cards") or {}),
                               *(() if s.get("claims") else ((cfg["CHECKBY_REPO"], n) for n in named_issues(s, cfg)))]))
    changed = []
    for r, n in refs:
        key = (r, str(n))
        if used is None and key in _fresh_this_run:
            continue
        old = _brief_cache.get(key) if used is None else used.get(key)
        cur = fresh_brief(r, n, cfg, now)  # a key already read in this run is taken as is
        if r == cfg["CHECKBY_REPO"] and (cur != old or (used is not None and cur is None)):
            changed.append(str(n))
    return changed


BRIEF_STATE_RE = re.compile(r"\Adelivery #\d+: (\w+)")
BRIEF_KIND_RE = re.compile(r"\Adelivery #\d+: [^\n]*? -> (\w+)")
CLAIMANT_RE = re.compile(r"(?m)^\s*claimant:.*?session ([0-9A-Za-z-]+)(?: \(.*?\))?; the step is that session's")
OWNER_END_RE = re.compile(r"\A\s*owner: .+ wakes it; no watcher needed, and the session may end\Z")
CHECKBY_AT_RE = re.compile(r"check-by(?: scheduled for)?:? (\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)")


def _same_session(a, b):
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


# delivery_state.py appends lines after the owner / check-by-scheduled line that end a wait: `  judge: ...` (#7364),
# `  redundant check-by ...` (#7121) and the board estimate `board: ...` (#7270). They are the oracle's own trailer, not
# free text, so the line that ends a claim is the last line before them (stima-api #7001 check-by of 2026-11-07).
TRAILER_RES = (re.compile(r"\Aboard: (?:本地推算|無法本地推算) "),
               re.compile(r"\A  judge: \S"),
               re.compile(r"\A  redundant check-by \d{4}-\d\d-\d\dT\S+: the event-router wakes this session on "))


def _oracle_last(brief, rx):
    """The oracle's deciding line when `rx` (a whole-line pattern) matches the last line before the trailer and no
    other line of the brief: at most one board line, one judge line and one redundant-check-by line are dropped from
    the end, in that order. A trailer-shaped or `rx`-shaped line anywhere else is free text from a comment (the
    oracle prints each of these once, at a fixed place), and the brief then has no deciding line ("")."""
    lines = brief.rstrip("\n").split("\n")
    for trailer in TRAILER_RES:
        if len(lines) > 1 and trailer.match(lines[-1]):
            lines.pop()
    last = lines[-1]
    if any(trailer.match(last) for trailer in TRAILER_RES) or sum(1 for ln in lines if rx.match(ln)) != 1:
        return ""
    return last if rx.match(last) else ""


def classify_claim(brief, sid, now, others=(), mine=()):
    """(`ended`|`owed`|`unknown`, overdue) from one oracle brief for a session that is idle.

    `ended` only on a closed issue, on the oracle's own last line (`owner: ... the session may end`) under a
    `-> wait` header, or when the step is claimed by another LIVE session (`others`: their ids). Check-by text is
    free text from issue comments, so a phrase anywhere else in the brief never ends a claim. The claimant is
    this session's when it is `sid` or a worktree marker this session owns (`mine`: a /clear changes the sid
    but not the marker); an id that is neither mine nor another live session's is `unknown` (kept)."""
    if not brief:
        return "unknown", False
    m = BRIEF_STATE_RE.match(brief)
    k = BRIEF_KIND_RE.match(brief)
    last = _oracle_last(brief, OWNER_END_RE)
    if m and m.group(1).lower() == "closed":
        return "ended", False
    if k and k.group(1) == "wait" and OWNER_END_RE.match(last):
        return "ended", False
    c = CLAIMANT_RE.search(brief)
    if not c or not (k and k.group(1) == "agent"):
        return "unknown", False
    other = c.group(1)
    if _same_session(other, sid) or any(_same_session(other, x) for x in mine):
        pass  # this session's own step
    elif any(_same_session(other, x) for x in others):
        return "ended", False
    else:
        return "unknown", False
    overdue = False
    for at in CHECKBY_AT_RE.findall(brief):
        try:
            tt = calendar.timegm(time.strptime(at[:16], "%Y-%m-%dT%H:%M"))
        except ValueError:
            continue
        overdue = overdue or tt < now
    return "owed", overdue


CHECKBY_END_RE = re.compile(r"\A\s*check-by scheduled for (\d{4}-\d\d-\d\dT[\d:]+Z?); the stranded-step dispatcher wakes "
                            r"the session then: end the turn\.\Z")
STOP_HEAD_RE = re.compile(r"\Adelivery #\d+: [^\n]*? -> stop (\S+)")
# delivery_state.brief(): `  stop: <reason> (reported)` once the stop marker is on the issue, `  stop: <reason>; post once
# with <marker>` while the session still owes it (stima-api #6945: an unreported stop is the session's step).
STOP_REPORTED_RE = re.compile(r"(?m)^  stop: (\S+) \(reported\)$")
WAKE_LINE_RE = re.compile(r"(?m)^  wake: (\S.*)$")
# delivery_state.py's own claim and check-by grammar (CLAIM_RE, CLAIM_SESSION_RE, CHECK_BY_RE), read the same way: a
# claim is a comment's first line outside code; a check-by in code or an HTML comment schedules nothing.
CLAIM_LINE_RE = re.compile(r"^[ \t*_]*claimed by\b", re.I)
_SESSION_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?"
CLAIM_SID_RE = re.compile(rf"\bsession[ \t*_]*(?:`({_SESSION_ID})`|\(({_SESSION_ID})\)|({_SESSION_ID})\b)", re.I)
CHECKBY_STAMP_RE = re.compile(r"(?<![\w-])check-by:?[ \t]+(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(?:Z|[+-]00:00)")
FENCE_RE = re.compile(r"(?ms)^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]{0,3}\1[ \t]*$|\Z)")
HTML_COMMENT_RE = re.compile(r"(?s)<!--.*?-->")
INDENTED_RE = re.compile(r"(?m)^(?: {4}|\t).*$")
INLINE_CODE_RE = re.compile(r"(`+)[^`\n].*?\1")


def _cell(text, limit=160):
    """One table-safe line."""
    return " ".join(str(text).replace("|", "/").split())[:limit]


def _iso_epoch(stamp):
    """Epoch of `YYYY-MM-DDTHH:MM[:SS]...` read as UTC; None when it does not parse."""
    s = str(stamp or "")
    for n, fmt in ((19, "%Y-%m-%dT%H:%M:%S"), (16, "%Y-%m-%dT%H:%M")):
        try:
            return calendar.timegm(time.strptime(s[:n], fmt))
        except ValueError:
            pass
    return None


def _outside_code(body):
    """A comment's text outside fenced and indented code and HTML comments (delivery_state._readable, less inline)."""
    return INDENTED_RE.sub("", HTML_COMMENT_RE.sub("", FENCE_RE.sub("", str(body or "").replace("\r\n", "\n"))))


def oracle_not_mine(brief):
    """(`stop`|`wait`, why, due epoch or None) when the oracle's brief says the step is not this session's, else None
    (stima-api #7001). Pure parse; claim_class() adds the bindings that need the issue.

    Only the oracle's own lines count, never free text from an issue comment (the same rule as classify_claim): a
    `-> stop <reason>` header with the oracle's `  stop: <reason> (reported)` line and a `wake:` line (the stop is on
    the issue and a person or a record wakes it), or a `-> wait` header whose last line is the oracle's `check-by
    scheduled for <iso>; the stranded-step dispatcher wakes the session then`. An `agent` step, a stop the session has
    not reported yet (`; post once with <marker>`: it still owes that comment), a stop nothing wakes,
    and a wait with no check-by yet are the session's."""
    if not brief:
        return None
    k = BRIEF_KIND_RE.match(brief)
    last = _oracle_last(brief, CHECKBY_END_RE)
    if k and k.group(1) == "stop":
        head, rep, wake = STOP_HEAD_RE.match(brief), STOP_REPORTED_RE.search(brief), WAKE_LINE_RE.search(brief)
        if head and rep and rep.group(1) == head.group(1) and wake:
            return "stop", _cell(f"stop {head.group(1)} (reported); wake: {wake.group(1)}"), None
    elif k and k.group(1) == "wait":
        m = CHECKBY_END_RE.match(last)
        if m and _iso_epoch(m.group(1)) is not None:
            return "wait", f"wait check-by {m.group(1)}; the dispatcher wakes it", _iso_epoch(m.group(1))
    return None


def wait_bound(repo, num, s, mine, cfg, due):
    """True only when the posted check-by the wait names is this session's own (stima-api #7001 P1-2): the oracle's
    `--json` claimant is this session (its id or a worktree marker it owns), its pending check-by is `due`, and a
    comment scheduling that check-by was posted after this session's newest claim. The issue-wide earliest check-by
    can be another session's or a former owner's (a 7-day tripwire); anything unread or unmatched is False (kept).
    None when the claimant is this session and the oracle also reports a due check (stima-api#12453 Q2): the session
    owes that check's result, an agent step of its own, whatever its next check-by says; claim_class() calls it owed."""
    d = oracle_json(repo, num, cfg)
    if not isinstance(d, dict):
        return False
    c = d.get("claimant")
    cs = str(c.get("session") or "").lower() if isinstance(c, dict) else ""
    if not (_same_session(cs, s["sid"].lower()) or any(_same_session(cs, str(x).lower()) for x in mine)):
        return False
    if d.get("due_check"):
        return None
    if _iso_epoch(d.get("pending_check_by")) != due:
        return False
    comments = issue_comments(repo, num)
    if not comments:
        return False
    claimed = scheduled = None
    for cm in comments:
        at = _iso_epoch(cm.get("createdAt"))
        if at is None:
            continue
        text = _outside_code(cm.get("body"))
        first = next((ln for ln in text.splitlines() if ln.strip()), "")
        sm = CLAIM_SID_RE.search(first) if CLAIM_LINE_RE.match(first) else None
        if sm and _same_session(next(filter(None, sm.group(1, 2, 3))).lower(), cs):
            claimed = at if claimed is None or at > claimed else claimed
        if any(_iso_epoch(m.group(1)) == due for m in CHECKBY_STAMP_RE.finditer(INLINE_CODE_RE.sub("", text))):
            scheduled = at if scheduled is None or at > scheduled else scheduled
    return claimed is not None and scheduled is not None and scheduled > claimed


def claim_class(brief, repo, num, s, at, mine, cfg):
    """classify_claim() plus the not-mine rule: under ORACLE_NOT_MINE=apply an `unknown` claim whose brief names
    another waker is `ended`, recorded in s["oracle_not_mine"][num] for the report and the close log. Never for a
    NEVER_CLOSE session (the exemption is a separate rule, #7001 non-goals), nor for one whose reply names BLOCKED:#N,
    asks the person a question, or cannot be read (empty, or no transcript).

    A stop still keeps the session while the issue has a pending or due check-by (checkby_state() not CLEAR): at a
    stop the dispatcher does not take a due check (delivery_state `_deferred` does not run), so the session is the
    only one to answer it. A wait's check-by is the one the brief names, so it needs no second look; it needs
    wait_bound() instead, and a scheduled time still ahead of `at` (a cached brief can name a past one). A wait on this
    session's own card that also has a due check is `owed` (overdue): the due check's result is the session's step
    (stima-api#12453 Q2), so neither the not-mine close nor DONE_RELEASE ends it."""
    cls, overdue = classify_claim(brief, s["sid"], at, s.get("other_sids", ()), mine)
    if cls == "unknown" and cfg.get("ORACLE_NOT_MINE") == "apply":
        names = [n for n in (s["tmux"], s.get("name")) if n]
        nm = oracle_not_mine(brief)
        if not nm or name_hit(never_patterns(cfg), names):
            return cls, overdue
        # stima-api#12453: a reply naming BLOCKED:#N (BLOCKED_RE, as shadow_verdict() reads it for state_gates()) or
        # asking the person something (done_question(), DONE_RELEASE's `question:`) waits on a person in its own
        # conversation: the claim stays unknown. So does one with no reply to read (an empty last_text, or no
        # transcript: DONE_RELEASE's `no-transcript`), where neither check can see a BLOCKED:#N or a question.
        text = s.get("last_text") or ""
        if not text.strip() or not transcript_path(s["sid"]) or BLOCKED_RE.search(text) or done_question(s):
            return cls, overdue
        kind, why, due = nm
        if kind == "stop" and checkby_state(repo, num, cfg) != "CLEAR":
            return cls, overdue
        if kind == "wait":
            bound = due > at and wait_bound(repo, num, s, mine, cfg, due)
            if bound is None:
                return "owed", True
            if not bound:
                return cls, overdue
        s.setdefault("oracle_not_mine", {})[num] = why
        return "ended", False
    return cls, overdue


_claim_cache = {}
_comments_cache = {}


def issue_comments(repo, num, cfg=None):
    """The issue's comments from one `gh issue view` per issue and run, however many sessions ask; None when gh
    could not say. A failure is remembered for the run as well (stima-api#11279): every _decide() trial and
    done_alive() asks again, and each uncached failure could wait 60 s. With `cfg`, the read is also cut to the
    oracle deadline (ORACLE_DEADLINE_SECONDS) and not started past it."""
    key = (repo, num)
    if key not in _comments_cache:
        timeout = 60 if cfg is None else oracle_timeout(cfg, 60)
        comments = None
        if timeout:
            rc, out = run(["gh", "issue", "view", str(num), "-R", repo, "--json", "comments",
                           "-q", ".comments"], timeout)
            try:
                comments = json.loads(out) if rc == 0 else None
            except (ValueError, TypeError):
                comments = None
            if not isinstance(comments, list):
                comments = None
        _comments_cache[key] = comments
    return _comments_cache[key]


def claim_time(repo, num, sid):
    """Epoch of the newest `Claimed by ... session <sid>` comment on the issue; None when unknown."""
    key = (repo, num, sid)
    if key not in _claim_cache:
        at = None
        try:
            comments = issue_comments(repo, num)
            if comments is None:
                raise ValueError("no comments")
            for c in comments:
                if re.search(r"Claimed by[^\n]*session\s+" + re.escape(sid), c.get("body") or ""):
                    t = calendar.timegm(time.strptime(c["createdAt"], "%Y-%m-%dT%H:%M:%SZ"))
                    at = t if at is None or t > at else at
        except (ValueError, TypeError, KeyError, AttributeError):
            at = None
        _claim_cache[key] = at
    return _claim_cache[key]


# ---------- transcript ----------

def transcript_path(sid):
    hits = glob.glob(str(PROJECTS_DIR / "*" / f"{sid}.jsonl"))
    return Path(hits[0]) if hits else None


def blocks(entry):
    c = entry.get("message", {}).get("content")
    return c if isinstance(c, list) else []


CRON_TTL = 7 * 86400  # Claude Code expires a recurring session cron after 7 days


def cron_pending(inp, created, now):
    """Whether a CronCreate can still fire: a one-shot pinned to a date that has passed already fired
    (and nobody calls CronDelete on it), and a recurring one expires CRON_TTL after creation."""
    if str(inp.get("recurring", True)).lower() not in ("false", "0"):
        return now - created < CRON_TTL
    f = str(inp.get("cron", "")).split()
    if len(f) != 5 or not all(x.isdigit() for x in f[:4]):
        return True  # not a pinned date: count it, as before
    year = time.localtime(created).tm_year
    at = time.mktime((year, int(f[3]), int(f[2]), int(f[1]), int(f[0]), 0, 0, 0, -1))
    if at < created:  # a pinned date earlier in the year than the creation means next year
        at = time.mktime((year + 1, int(f[3]), int(f[2]), int(f[1]), int(f[0]), 0, 0, 0, -1))
    return at > now - 120


def ts(entry):
    try:
        return calendar.timegm(time.strptime(entry["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, ValueError):
        return 0


# stima-api#11279: inputs the harness types or injects that are not a prompt. After an account switch rc-reconnect types
# `/remote-control` and `/rename <name>` into every pane; each moved statusUpdatedAt (the idle clock) and the rename's
# injected reminder read as a prompt, which voided said_done(). The shapes are copied from a real transcript (Claude
# Code 2.1.323, session 7d0b5a89, lines 10373-10381), nothing is matched on a guess:
#   {"type":"system","subtype":"local_command","content":"<command-name>/rename</command-name>\n   <command-message>rename
#     </command-message>\n   <command-args>credit-alerts</command-args>"}            (the same for /remote-control)
#   {"type":"system","subtype":"local_command","content":"<local-command-stdout>...","commandRun":{"command":"rename",...}}
#   {"type":"system","subtype":"bridge_status","content":"/remote-control is active · Continue here, ..."}
#   {"type":"user","isMeta":true,"message":{"content":"<system-reminder>\nThe user named this session \"credit-alerts\".
#     This may indicate the session's focus or intent.\n</system-reminder>"}}          (no `origin`: a peer message has one)
SYSTEM_COMMANDS = ("rename", "remote-control")
LOCAL_COMMAND_RE = re.compile(r"\A<command-name>/(rename|remote-control)</command-name>\s*"
                              r"<command-message>\1</command-message>\s*<command-args>[^<]*</command-args>\s*\Z")
SESSION_NAMED_RE = re.compile(r"\A<system-reminder>\nThe user named this session \"[^\n]*\"\. This may indicate the "
                              r"session's focus or intent\.\n</system-reminder>\Z")
SYSTEM_INPUT_SLACK = 120  # seconds between a system input and the statusUpdatedAt it moved (measured: 0-1 s)


def system_input(e):
    """True for a transcript record that is one of the harness inputs above: never a prompt, never activity."""
    if e.get("isSidechain"):
        return False
    content = e.get("content") if isinstance(e.get("content"), str) else ""
    if e.get("type") == "system":
        if e.get("subtype") == "bridge_status":
            return content.startswith("/remote-control is active")
        if e.get("subtype") == "local_command":
            cmd = e.get("commandRun") if isinstance(e.get("commandRun"), dict) else {}
            return bool(LOCAL_COMMAND_RE.match(content)) or (
                cmd.get("command") in SYSTEM_COMMANDS and content.startswith("<local-command-stdout>"))
        return False
    if e.get("type") == "user" and e.get("isMeta") is True and not e.get("origin"):
        c = (e.get("message") or {}).get("content") if isinstance(e.get("message"), dict) else None
        return isinstance(c, str) and bool(SESSION_NAMED_RE.match(c))
    return False


def quiet_since(status, status_at, facts):
    """(epoch the session last did something, why) for the idle clock. statusUpdatedAt, except for an idle session whose
    status was last moved by a system input (stima-api#11279): the newest system input is newer than the newest real
    record (a prompt, a reply, a tool result) and statusUpdatedAt sits on it (within SYSTEM_INPUT_SLACK). Then the
    clock runs from the real record. Anything else, an unreadable transcript included, keeps statusUpdatedAt."""
    act, sysin = facts.get("activity_at") or 0, facts.get("sysinput_at") or 0
    if (status == "idle" and isinstance(status_at, (int, float)) and act and sysin > act
            and sysin - 5 <= status_at <= sysin + SYSTEM_INPUT_SLACK):
        return act, "system-input"
    return status_at, ""


SCAN_CACHE_VERSION = 2  # 2: a cron is [created, inputs, job id, tool_use id]; a delete cancels by id
SCAN_TAIL_CHECK = 64  # bytes before the cached offset compared with the file before the cache is trusted
SCAN_CACHE_KEEP = 3 * 86400  # an entry nobody asked for this long is dropped


def _scan_state():
    return {"wake": None, "crons": []}


# The CronCreate answer names the job a CronDelete later cancels (Claude Code 2.1.323: "Scheduled recurring job <id>
# (...). Auto-expires after N days. ...", "Scheduled one-shot task <id> ... It will fire once then auto-delete.").
CRON_JOB_RE = re.compile(r"\bScheduled (?:recurring job|one-shot task) ([A-Za-z0-9_-]+)")


def cron_job_id(content):
    """The job id in a CronCreate tool_result, or None when it cannot be read: such a cron no delete can cancel."""
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    m = CRON_JOB_RE.search(content) if isinstance(content, str) else None
    return m.group(1) if m else None


def _scan_apply(state, line):
    """Fold one transcript line into the pending ScheduleWakeup / CronCreate / CronDelete state. The newest wakeup
    wins; a cron is kept as [created, the two inputs cron_pending() reads, job id, tool_use id until its answer is
    read]. A CronDelete cancels only the cron whose job id it names (review of 5042292: subtracting every delete let
    the delete of a one-shot that had already fired cancel a live cron); a delete that names no cron held here, or a
    cron whose answer gave no id, changes nothing, so a doubt counts the cron as pending."""
    waiting = [c[3] for c in state["crons"] if c[3]]
    if (b'"ScheduleWakeup"' not in line and b'"Cron' not in line
            and not any(t.encode() in line for t in waiting)):
        return
    try:
        e = json.loads(line)
    except ValueError:
        return
    if not isinstance(e, dict) or e.get("isSidechain") or not isinstance(e.get("message"), dict):
        return
    if e.get("type") == "user":
        for b in blocks(e):
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in waiting:
                for c in state["crons"]:
                    if c[3] == b["tool_use_id"]:
                        c[2], c[3] = cron_job_id(b.get("content")), None
        return
    if e.get("type") != "assistant":
        return
    for b in blocks(e):
        if not isinstance(b, dict) or b.get("type") != "tool_use":
            continue
        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
        if b.get("name") == "ScheduleWakeup":
            state["wake"] = [ts(e), float(inp.get("delaySeconds") or 0), bool(inp.get("stop"))]
        elif b.get("name") == "CronCreate":
            tid = b.get("id") if isinstance(b.get("id"), str) and b.get("id") else None
            state["crons"].append([ts(e), {k: inp[k] for k in ("recurring", "cron") if k in inp}, None, tid])
        elif b.get("name") == "CronDelete":
            job = inp.get("id")
            hit = next((i for i, c in enumerate(state["crons"]) if isinstance(job, str) and job and c[2] == job), None)
            if hit is not None:
                del state["crons"][hit]


def _scan_entry_valid(path, st, entry):
    """A cached scan is reused only for the same file (inode) that has not shrunk below the offset and whose bytes just
    before that offset are the ones the scan ended on. A transcript is append-only: anything else is read again."""
    try:
        off, tail = int(entry["off"]), bytes.fromhex(entry["tail"])
        if entry["ino"] != st.st_ino or off < 0 or off > st.st_size or not isinstance(entry["crons"], list) \
                or not all(isinstance(c, list) and len(c) == 4 for c in entry["crons"]):
            return False
        if not off:
            return True
        with open(path, "rb") as f:
            f.seek(off - len(tail))
            return f.read(len(tail)) == tail
    except (KeyError, TypeError, ValueError, OSError):
        return False


def scan_transcript(path, now, deadline=None, cache=None):
    """(state, complete): what the whole transcript says about pending wakeups and crons. With a `cache` ({path: entry})
    only the bytes appended since the entry was written are read, and the entry is moved to the last complete line; a
    last line without its newline (a record being written) counts for this call and is read again whole next time.
    `deadline` (time.monotonic()): past it the scan stops, keeps what it read in the cache and returns complete False."""
    st = path.stat()
    key = str(path)
    entry = cache.get(key) if cache is not None else None
    state, off = _scan_state(), 0
    if entry and _scan_entry_valid(path, st, entry):
        state = {"wake": entry.get("wake"), "crons": [list(c) for c in entry["crons"]]}
        off = int(entry["off"])
    complete, n, final = True, 0, None
    with open(path, "rb") as f:
        f.seek(off)
        for line in f:
            if not line.endswith(b"\n"):
                final = {"wake": state["wake"], "crons": [list(c) for c in state["crons"]]}
                _scan_apply(final, line)
                break
            _scan_apply(state, line)
            off += len(line)
            n += 1
            if deadline is not None and n % 256 == 0 and time.monotonic() > deadline:
                complete = False
                break
        if cache is not None:
            f.seek(max(0, off - SCAN_TAIL_CHECK))
            tail = f.read(min(off, SCAN_TAIL_CHECK))
            state["crons"] = [c for c in state["crons"] if cron_pending(c[1], c[0], now)]  # one that is over stays over
            cache[key] = {"ino": st.st_ino, "off": off, "tail": tail.hex(), "seen": now, **state}
    return (final or state), complete


def load_scan_cache(path):
    """{transcript path: entry} from the cache file; {} for a file that is missing, broken or of another version."""
    try:
        doc = json.loads(Path(path).read_text())
        files = doc["files"]
        if doc.get("v") != SCAN_CACHE_VERSION or not isinstance(files, dict):
            return {}
        return {k: v for k, v in files.items() if isinstance(v, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def save_scan_cache(path, cache, now):
    """Write the cache beside the sessions.json it serves, atomically; an entry unused for SCAN_CACHE_KEEP is dropped."""
    keep = {k: v for k, v in cache.items() if isinstance(v.get("seen"), (int, float)) and now - v["seen"] < SCAN_CACHE_KEEP}
    cache.clear()
    cache.update(keep)
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"v": SCAN_CACHE_VERSION, "files": keep}))
        os.replace(tmp, path)
    except OSError:
        pass  # the next run scans again, as before the cache


def transcript_facts(path, now, deadline=None, cache=None):
    """What the transcript says about the session. `cache` and `deadline`: see scan_transcript(); the facts then carry
    `scan_unread` True when the scan was cut, and the pending wakeup and crons are those found so far."""
    facts = {"loop": False, "crons": 0, "last_text": "", "text_at": 0, "asking": False, "prompt_at": 0,
             "activity_at": 0, "sysinput_at": 0, "scan_unread": False}
    if not path:
        return facts
    state, complete = scan_transcript(path, now, deadline, cache)
    facts["scan_unread"] = not complete
    wake = state["wake"]
    # A wakeup that already fired left its turn; only a future one is pending.
    facts["loop"] = bool(wake) and not wake[2] and wake[0] + wake[1] > now - 120
    facts["crons"] = sum(1 for created, inp, *_ in state["crons"] if cron_pending(inp, created, now))
    with open(path, "rb") as f:
        offset = max(0, path.stat().st_size - TAIL_BYTES)
        f.seek(offset)
        tail = f.read().split(b"\n")[1 if offset else 0:]  # a mid-file seek lands inside a line
    last = None
    for line in tail:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if system_input(e):  # stima-api#11279: neither a prompt nor activity
            facts["sysinput_at"] = max(facts["sysinput_at"], ts(e))
            continue
        if e.get("type") == "user" and not e.get("isSidechain"):
            # A prompt: a person's or a peer's message, anything but a tool result. Meta entries count too (a peer
            # message is one), which only makes a prompt look newer: fail-closed for the done-grace and state gates.
            c = e.get("message", {}).get("content")
            if isinstance(c, str) or any(isinstance(b, dict) and b.get("type") != "tool_result"
                                         for b in (c if isinstance(c, list) else [])):
                facts["prompt_at"] = max(facts["prompt_at"], ts(e))
            facts["activity_at"] = max(facts["activity_at"], ts(e))
            continue
        if e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        facts["activity_at"] = max(facts["activity_at"], ts(e))
        last = e
        text = "\n".join(b.get("text", "") for b in blocks(e) if b.get("type") == "text").strip()
        if text:
            facts["last_text"] = text
    if last:
        # text_at is when the reply that ends the transcript was written; a tool call after the text leaves it 0
        facts["text_at"] = ts(last) if any(b.get("type") == "text" and b.get("text", "").strip()
                                           for b in blocks(last)) else 0
        facts["asking"] = any(b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion"
                              for b in blocks(last))
    return facts


def subagent_activity(sid, now, quiet_minutes):
    """Subagent and workflow transcripts of this session written in the last quiet_minutes.
    They run inside the claude process: no child process shows them, and status may read idle."""
    recent = 0
    for sub in ("subagents", "workflows"):
        for f in PROJECTS_DIR.glob(f"*/{sid}/{sub}/**/*"):
            try:
                recent += f.is_file() and now - f.stat().st_mtime < quiet_minutes * 60
            except OSError:
                continue
    return recent


def missing_handoffs(cfg, text):
    """Concrete paths under HANDOFF_ROOT named in the last message that do not exist."""
    if not cfg["HANDOFF_ROOT"]:
        return []
    root = os.path.expanduser(cfg["HANDOFF_ROOT"]).rstrip("/") + "/"
    out = []
    for raw in PATH_RE.findall(text):
        path = os.path.expanduser(raw.rstrip(".,)"))
        if path.startswith(root) and path != root and not os.path.exists(path) and path not in out:
            out.append(path)
    return out


# ---------- gather and decide ----------

SKIPPED = []  # (label, reason, live) for every session file gather did not return; reset by each gather()
SKIPPED_INFO = {}  # label -> {"name", "sid", "status", "idle_min" (None: unknown), "pid"}: the `unjudged` report rows


def _skip(d, f, reason, live, now=None):
    label = " ".join(x for x in (d.get("name") or "", f"tmux={d.get('tmux')}" if d.get("tmux") else "",
                                 f"sid={str(d.get('sessionId') or f.stem)[:8]}", f"pid={d.get('pid')}") if x)
    SKIPPED.append((label, reason, live))
    at = d.get("statusUpdatedAt")
    idle = (now - at / 1000) / 60 if now is not None and isinstance(at, (int, float)) else None
    tmux_name = str(d.get("tmux") or "").split(":", 1)[0]
    SKIPPED_INFO[label] = {"name": d.get("name") or tmux_name or "-", "sid": str(d.get("sessionId") or f.stem)[:8],
                           "full_sid": str(d.get("sessionId") or f.stem), "tmux": tmux_name,
                           "status": d.get("status") or "-", "idle_min": idle, "pid": d.get("pid")}


def claim_why(owned, repos):
    """Why gather found no claim for a session ("" when it found one): the reaper's only claim source is the issue
    number in the branch of a worktree the session owns (its marker, or the cwd inside it), on a GitHub repo."""
    if not owned:
        return "no-worktree"
    if not any(ISSUE_RE.search(w["branch"]) or WORD_ISSUE_RE.search(w["branch"]) for w in owned):
        return "no-issue-branch:" + ",".join(w["path"].name for w in owned)
    if not any(r for r in repos):
        return "no-github-remote"
    return ""


def attached_pane(table, sid, session_ids):
    """Bind a background job for classification only. Never infer ownership from arbitrary arguments.

    Claude accepts abbreviated session ids; require at least eight characters and one matching session file.
    A second attaching pane is ambiguous, so it is not safe to attribute its screen to this job.
    """
    attach = []
    for pid, (_, _, command) in table.items():
        try:
            args = shlex.split(command)
        except ValueError:
            continue
        if len(args) != 3 or not CLAUDE_CMD.search(args[0]) or args[1] != "attach":
            continue
        target = args[2]
        if target == sid or (len(target) >= 8 and sid.startswith(target)
                             and sum(s.startswith(target) for s in session_ids) == 1):
            attach.append(pid)
    if not attach:
        return None
    rc, panes = tmux("list-panes", "-a", "-F", "#{pane_id}")
    if rc:
        return None
    matches = []
    for pane in set(panes.splitlines()):
        if not re.fullmatch(r"%[0-9]+", pane):
            continue
        state = pane_state(pane)
        if state:
            for pid in attach:
                if is_ancestor(table, state["pane_pid"], pid):
                    matches.append((pane, state, pid))
    return matches[0] if len(matches) == 1 else None


def gather(cfg, now, include_bg=False):
    """The live sessions the reaper judges. With include_bg (session_state.py, stima-api #7061) a background session
    no pane attaches to is returned too, marked `unattached` with no pane, and still listed in SKIPPED as `kind:bg`:
    the reaper's sweep drops it (it never closes a bg session), the state producer judges it."""
    table = ps_table()
    wts = worktrees(cfg)
    found = []
    SKIPPED.clear()
    SKIPPED_INFO.clear()
    records = []
    for f in sorted(SESSIONS_DIR.glob("*.json")):
        try:
            records.append((f, json.loads(f.read_text())))
        except (OSError, ValueError):
            continue
    session_ids = {d["sessionId"] for _, d in records if isinstance(d.get("sessionId"), str)}
    # stima-api#11279: the transcript scan keeps what it found per file between runs (cfg["_scan_cache"], set by main()
    # beside the shadow counters), and the cache is written however gather() ends
    store = cfg.get("_scan_cache")
    _SCAN["cache"] = load_scan_cache(store) if store else None
    try:
        return _gather(cfg, now, include_bg, table, wts, found, records, session_ids)
    finally:
        if store and _SCAN["cache"] is not None:
            save_scan_cache(store, _SCAN["cache"], now)
        _SCAN["cache"] = None


_SCAN = {"cache": None}  # the transcript scan cache of the gather() in progress


def _gather(cfg, now, include_bg, table, wts, found, records, session_ids):
    for f, d in records:
        pid = d.get("pid")
        running = pid in table
        kind = d.get("kind")
        if kind not in ("interactive", "bg"):
            _skip(d, f, f"kind:{d.get('kind')}", running, now)
            continue
        if kind == "interactive" and not d.get("tmux"):
            _skip(d, f, "no-tmux-field", running, now)
            continue
        alive = running and " ".join(d.get("procStart", "").split()) == table[pid][1]
        if not alive:
            _skip(d, f, "procstart-mismatch" if running else "pid-gone", running, now)
            continue
        if gather_expired():  # a live session this run did not get to: unjudged, and nothing is closed on it
            _skip(d, f, "gather-budget", True, now)
            continue
        attach_pid = None
        if kind == "bg":
            bound = attached_pane(table, d.get("sessionId") or "", session_ids)
            if not bound:
                _skip(d, f, "kind:bg", True, now)
                if include_bg and d.get("sessionId"):
                    found.append(_record(cfg, now, table, wts, f, d, None, None, None))
                continue
            pane, state, attach_pid = bound
        else:
            pane = d["tmux"].rsplit(".", 1)[-1]
            state = pane_state(pane)
        if not state:
            _skip(d, f, f"pane-missing:{pane}", True, now)
            continue
        if not is_ancestor(table, state["pane_pid"], attach_pid if kind == "bg" else pid):
            _skip(d, f, f"pane-ancestor-mismatch:{pane}", True, now)
            continue  # a pane that no longer holds this claude
        found.append(_record(cfg, now, table, wts, f, d, pane, state, attach_pid))
    # Only attached sessions count as another live session (stima-api #7061 review): a background loop that holds the
    # same claim must not turn an interactive session's claim into "another session's" (`ended`), as before include_bg.
    attached = [o for o in found if not o.get("unattached")]
    for s in found:
        s["other_sids"] = [o["sid"] for o in attached if o is not s and o["sid"]]
        s["other_claims"] = {ref for o in attached if o is not s for ref in o["claims"]}
    return found


def _record(cfg, now, table, wts, f, d, pane, state, attach_pid):
    """One gathered session. `state` None: a background session no pane attaches to (no screen, no tmux name)."""
    kind, pid = d.get("kind"), d.get("pid")
    sid, cwd = d["sessionId"], d.get("cwd", "")
    owned = [w for w in wts if w["marker"] == sid
             or (cwd + "/").startswith(str(w["path"]) + "/")]
    claims, repos = [], []
    for w in owned:
        claim = branch_issue(w["branch"], w["repo"], cfg["CHECKBY_REPO"])
        repos.append(claim[0] if claim else "")
        if claim and claim not in claims:
            claims.append(claim)
    facts = transcript_facts(transcript_path(sid), now, RUN_START + GATHER_BUDGET, _SCAN["cache"])
    status_at = d.get("statusUpdatedAt")
    # stima-api#11279: the idle clock runs from the last real activity when only a system input (rc-reconnect's
    # /remote-control and /rename) moved statusUpdatedAt; quiet_since() keeps statusUpdatedAt in every other case
    active_at, idle_from = quiet_since(d.get("status"), status_at / 1000 if isinstance(status_at, (int, float)) else None,
                                       facts)
    s = {
        "kind": kind, "attach_pid": attach_pid,
        "file": str(f), "pid": pid, "sid": sid, "cwd": cwd, "name": d.get("name", ""),
        "tmux": state["session"] if state else (d.get("name") or sid[:8]), "pane": pane or "",
        "status": d.get("status"),
        "status_at": d.get("statusUpdatedAt"), "start": table[pid][1],
        "fg": foreground(attach_pid if kind == "bg" else pid) if state else False,
        "vim": vim_mode(),
        "idle_min": (now - (active_at if isinstance(active_at, (int, float)) else now)) / 60,
        "active_at": active_at, "idle_from": idle_from,
        "bg_shells": [p for p, (pp, _, cmd) in table.items()
                      if pp == pid and "shell-snapshots/" in cmd],
        "scheduled": (Path(cwd) / ".claude" / "scheduled_tasks.json").exists(),
        "sub_active": subagent_activity(sid, now, float(cfg["SUBAGENT_QUIET_MINUTES"])),
        "screen_tail": "\n".join(state["screen"].rstrip("\n").split("\n")[-15:]) if state else "",
        "owned": owned, "claims": claims, "descendants": len(descendants(table, pid)),
        "claim_why": "" if claims else claim_why(owned, repos),
        "never_kill": never_kill_hit(table, state["pane_pid"] if state else pid, pid, cfg),
        **facts,
    }
    if state is None:
        s["unattached"] = True
    return s


SID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DONE_MARKER = "claude-task-done"


def _owned_dir(name, dir_fd=None):
    """An fd for directory `name` (relative to dir_fd when given), opened without following a link and owned by this
    user; None for anything else. Every step from the root down is opened this way, so a link swapped into the shared
    /tmp tree between a check and the write is never followed (stima-api#7106 security review)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if os.fstat(fd).st_uid == os.getuid():
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def _mark(dir_fd, label, sid, text_at, body, written, skipped):
    """Write the marker inside the open directory dir_fd, never through a link; an existing marker for this session
    no older than its reply is left as it is."""
    try:
        fd = os.open(DONE_MARKER, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if (st.st_uid == os.getuid() and st.st_mtime >= text_at
                    and os.read(fd, 4096).decode(errors="replace").startswith(f"session={sid}\n")):
                return
        finally:
            os.close(fd)
    except FileNotFoundError:
        pass
    except OSError as e:  # ELOOP: a link at the marker path
        skipped.append(f"{label}/{DONE_MARKER}: not written ({e.strerror or e})")
        return
    try:
        fd = os.open(DONE_MARKER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    except OSError as e:
        skipped.append(f"{label}/{DONE_MARKER}: not written ({e.strerror or e})")
        return
    try:
        if os.fstat(fd).st_uid != os.getuid():
            skipped.append(f"{label}/{DONE_MARKER}: not written (not owned by this user)")
            return
        os.write(fd, body.encode())
    finally:
        os.close(fd)
    written.append(f"{label}/{DONE_MARKER}")


def write_done_markers(cfg, sessions, now, skipped=None):
    """stima-api#7106: mark the scratchpads and job directory of every session whose newest reply, written after its
    last prompt, says SESSION-DONE. Only existing directories this user owns, reached without following a link from
    a root that is itself no link and this user's; a marker already naming the session and no older than that reply
    is left as it is. Returns the markers written; what was refused is appended to `skipped`."""
    skipped = [] if skipped is None else skipped
    if cfg.get("DONE_MARKER", "on") != "on":
        return []
    root = os.path.expanduser(cfg.get("SCRATCH_ROOT") or f"/tmp/claude-{os.getuid()}")
    jobs = os.path.expanduser(cfg.get("JOBS_DIR") or "~/.claude/jobs")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    # said_done(), not DONE_RE: the marker widens deletion, so only a reply that ENDS on a bare SESSION-DONE line,
    # outside a code fence and after the last prompt, counts; a reply that quotes or explains the line does not.
    done = [s for s in sessions if SID_RE.fullmatch(s.get("sid") or "") and said_done(s)]
    written = []
    if not done:
        return written
    for top, kind in ((root, "scratch"), (jobs, "jobs")):
        if not os.path.lexists(top):
            continue
        top_fd = _owned_dir(top)
        if top_fd is None:
            skipped.append(f"{top}: a link, not a directory or not this user's; nothing marked under it")
            continue
        try:
            parents = [(top_fd, top)]
            if kind == "scratch":
                parents = []
                for name in sorted(os.listdir(top_fd)):
                    fd = _owned_dir(name, top_fd)
                    if fd is not None:
                        parents.append((fd, f"{top}/{name}"))
            try:
                for s in done:
                    sid = s["sid"]
                    leaf = sid if kind == "scratch" else sid[:8]
                    for pfd, plabel in parents:
                        if not os.path.lexists(os.path.join(plabel, leaf)):
                            continue
                        fd = _owned_dir(leaf, pfd)
                        if fd is None:
                            skipped.append(f"{plabel}/{leaf}: a link, not a directory or not this user's; not marked")
                            continue
                        try:
                            _mark(fd, f"{plabel}/{leaf}", sid, s["text_at"], f"session={sid}\nat={stamp}\n",
                                  written, skipped)
                        finally:
                            os.close(fd)
            finally:
                for pfd, _ in parents:
                    if pfd != top_fd:
                        os.close(pfd)
        finally:
            os.close(top_fd)
    return written


# stima-api#12289 (Leo): AnyFast, infra, anyfast-pricing and relay-sop-N are never closed by any path. These patterns are
# added to PROTECT and NEVER_CLOSE wherever either is read, so no conf value (the live `NEVER_CLOSE=` is empty) removes
# them. `infra` is an exact name: `infra-tools` is not covered by it.
NAME_FLOOR = ("anyfast*", "infra", "relay-sop-*")


def name_hit(patterns, names):
    return any(fnmatch.fnmatch(n.lower(), p.lower()) for p in patterns for n in names if n)


def never_patterns(cfg):
    return [*cfg["NEVER_CLOSE"].split(), *NAME_FLOOR]


def protected(cfg, *names):
    return name_hit([*cfg["PROTECT"].split(), *NAME_FLOOR], names)


HELD_LOOKUPS = 20  # oracle reads one claim-less session may cost before the reaper stops asking and keeps it
CHECKBY_INDEX = HOME / ".claude" / "logs" / "stranded-step-dispatcher.checkby-index.json"


def indexed_checkbys():
    """Issue numbers in the stranded-step dispatcher's check-by index, or an empty set. The index lists only future
    wait check-bys its last scan saw, so it orders the oracle reads and never excludes one."""
    try:
        return {str(n) for n in json.loads(CHECKBY_INDEX.read_text())["entries"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def held_checkbys(s, cfg, skip=(), at=None):
    """OPEN or CLEAR for the open CHECKBY_REPO issues whose oracle names this session its claimant, found by one
    search for its id in issue comments (stima-api #10023: AnyFast's branches carry no issue number). Hits the
    dispatcher's index lists are asked first, and the first OPEN ends the reads. ["UNKNOWN"] when the search fails or
    is incomplete; UNKNOWN for an oracle that cannot say, or once HELD_LOOKUPS reads found no OPEN.
    s["held_found"] maps each issue read whose claimant is this session to its OPEN or CLEAR (held_gate() reads it).
    s["held_resume"] is (numbers, next index, markers) when the first OPEN ended the reads while its check-by was still
    ahead of `at`: held_gate() continues from there only if it reads that card's wait ended (stima-api#12377), so a
    session with no such card pays no more reads than before. s["held_left"] lists the hits not read (stima-api#12453:
    a card not read is never a released session's card).
    `skip`: issue numbers never read (the session's branch claims, which claim_class() and checkby_state() judge; a
    branch claim's own check-by here would retire #7001's not-mine wait close, stima-api#12205 review I1)."""
    repo = cfg["CHECKBY_REPO"]
    found = s["held_found"] = {}
    s["held_resume"] = None
    left = s["held_left"] = []
    rc, out = run(["gh", "api", "-X", "GET", "search/issues", "-f", f"q=repo:{repo} is:issue is:open "
                   f"{s['sid'][:8]} in:comments", "-f", "per_page=100",
                   "-q", r'"\(.incomplete_results) \(.total_count)", .items[].number'], 30)
    words = out.split()
    if rc != 0 or len(words) < 2 or words[0] != "false" or words[1] != str(len(words) - 2):
        return ["UNKNOWN"]
    idx = indexed_checkbys()
    nums = sorted((n for n in words[2:] if n not in {str(k) for k in skip}), key=lambda n: n not in idx)
    mine = [s["sid"].lower(), *(str(w["marker"]).lower() for w in s["owned"] if w.get("marker"))]
    states = []
    _held_read(s, cfg, nums, 0, mine, states, found, time.time() if at is None else at, None, left)
    return states


def _held_read(s, cfg, nums, start, mine, states, found, at, ended, left):
    """The read loop of held_checkbys(), from nums[start]. It ends at the first OPEN card unless `ended(n)` says the
    card's check-by is an own wait still ahead (held_gate() under apply), and then goes on to the next card. An early
    end on a pending check-by still ahead leaves s["held_resume"] for held_gate(). `left` is set, in place, to the
    numbers this read did not reach (empty when it read to the end)."""
    repo = cfg["CHECKBY_REPO"]
    left[:] = []
    for i in range(start, len(nums)):
        n = nums[i]
        if i == HELD_LOOKUPS:
            states.append("UNKNOWN")
            left[:] = nums[i:]
            break
        d = oracle_json(repo, n, cfg)
        if isinstance(d, dict) and d.get("state") == "closed":
            continue
        if not isinstance(d, dict) or not all(isinstance(d.get(k), str) for k in ("pending_check_by", "due_check")):
            states.append("UNKNOWN")
        elif any(_same_session(str((d.get("claimant") or {}).get("session") or "").lower(), m) for m in mine):
            states.append("OPEN" if d["pending_check_by"] or d["due_check"] else "CLEAR")
            found[str(n)] = states[-1]
            if states[-1] == "OPEN":
                ahead = _iso_epoch(d["pending_check_by"])
                if ended is not None and ended(str(n)):
                    continue
                if ended is None and not d["due_check"] and ahead is not None and ahead > at:
                    s["held_resume"] = (nums, i + 1, mine)
                left[:] = nums[i + 1:]
                break


HELD_CARD_ENDED = "held by a claim comment; the oracle reads its step ended"


def held_search(s, cfg, at):
    """s["_held"]: (states, {issue: OPEN|CLEAR}, [resume], [numbers not read]) of held_checkbys(), searched once per
    session and run; every later held_gate() on the session (or on a copy, held_copy()) reads it from here."""
    if "_held" not in s:
        s.pop("held_found", None)
        states = held_checkbys(s, cfg, [n for r, n in s["claims"] if r == cfg["CHECKBY_REPO"]], at)
        s["_held"] = (list(states), dict(s.pop("held_found", None) or {}), [s.pop("held_resume", None)],
                      list(s.pop("held_left", None) or []))
    return s["_held"]


def held_copy(held):
    """A copy of s["_held"] a trial may extend without changing the session's own."""
    states, found, resume, left = held
    return list(states), dict(found), [resume[0]], list(left)


def held_gate(s, cfg, at, mine, open_apply=False):
    """Keep reasons from the open CHECKBY_REPO cards the oracle names this session claimant of, whatever its branches
    say (stima-api#12205: autoscale-7981 was closed on its branch claim #7981, another session's step, while its
    comment-only claim #12165 had a check-by pending). One held_checkbys() search per session (kept on s["_held"], so the
    shadow trials and confirm_close() do not search again). A pending or due check-by is `check-by-open`, a search or
    oracle that cannot say is `check-by-unknown`; a CLEAR card not already a branch claim keeps the session unless
    claim_class() reads its step ended (`owed-step:#N`, else `held-unknown:#N`); an OPEN card claim_class() calls owed
    when asked (a due check beside its own check-by) adds `owed-step:#N` too. The ended ones go to s["held_cards"]:
    a close comments on them and never releases them, so the stranded-step dispatcher can resume this session.
    `open_apply` (done_release_held(), stima-api#12453): the OPEN cards are judged as under ORACLE_NOT_MINE=apply
    whatever the conf says; a CLEAR card keeps the judgement the conf gives it, so a person's reported stop the conf
    does not end stays `held-unknown:#N` at every idle time."""
    states, found, resume, left = held_search(s, cfg, at)
    repo, keep, cards, verdict = cfg["CHECKBY_REPO"], [], {}, {}
    open_cfg = dict(cfg, ORACLE_NOT_MINE="apply") if open_apply else cfg

    def cls_of(n, c=cfg):
        key = (n, c.get("ORACLE_NOT_MINE"))
        if key not in verdict:
            verdict[key] = claim_class(oracle_brief(repo, n, cfg, at), repo, n, s, at, mine, c)[0]
        return verdict[key]

    def waits_own(n):
        # stima-api#12383: an OPEN card ends only through claim_class()'s not-mine wait (wait_bound() proved the
        # check-by this session's own, still ahead), never on classify_claim()'s owner line, which reads no check-by
        return cls_of(n, open_cfg) == "ended" and n in (s.get("oracle_not_mine") or {})

    # stima-api#12377: a card whose check-by is pending is asked claim_class() too, but only under apply (the shadow
    # trial calls it so, and no read is spent otherwise): ended when the oracle's step is a wait on a check-by this
    # session posted itself, still ahead. Any other OPEN card keeps the session, as does every one in a mode that
    # does not ask; an OPEN card whose check-by is ahead ended the reads early, so they go on past it while it is ended.
    asked = open_cfg.get("ORACLE_NOT_MINE") == "apply"
    if asked and resume[0] and all(waits_own(n) for n, st in found.items() if st == "OPEN"):
        nums, start, owners = resume[0]
        resume[0] = None
        _held_read(s, cfg, nums, start, owners, states, found, at, waits_own, left)
    open_left = "OPEN" in states and not asked
    for n, st in found.items():
        if (repo, n) in s["claims"] or (st == "OPEN" and not asked):
            continue
        if st == "OPEN":
            open_left = open_left or not waits_own(n)
            if waits_own(n):
                cards[n] = s["oracle_not_mine"][n]
            elif cls_of(n, open_cfg) == "owed":  # stima-api#12453 Q2: a due check beside its own check-by, among others
                keep.append(f"owed-step:#{n}")
            continue
        cls = cls_of(n)
        if cls == "owed":
            keep.append(f"owed-step:#{n}")
        elif cls != "ended":
            keep.append(f"held-unknown:#{n}")
        else:
            cards[n] = (s.get("oracle_not_mine") or {}).get(n) or HELD_CARD_ENDED
    if open_left:
        keep.insert(0, "check-by-open")
    elif "UNKNOWN" in states:
        keep.insert(0, "check-by-unknown")
    s["held_states"], s["held_cards"] = list(states), cards
    return keep


def close_claims(s, cfg):
    """(claims, not-mine notes) a close comments on: the branch claims plus the held cards (held_gate()), which are
    never released (their note puts them on the not-mine path of finish_close())."""
    held = [(cfg.get("CHECKBY_REPO"), n) for n in s.get("held_cards") or {}]
    claims = [*s["claims"], *(r for r in held if r not in s["claims"])]
    return claims, {**(s.get("held_cards") or {}), **(s.get("oracle_not_mine") or {})}


def idle_list(cfg, seen, now):
    """Report-only list of long-idle sessions without a claim (for a person); decides nothing."""
    hours = float(cfg["IDLE_LIST_HOURS"])
    if hours <= 0:
        return
    names = cfg["IDLE_LIST_EXCLUDE"].split()
    rows = [f"| {s['tmux']} | `{s['sid'][:8]}` | {s['status']} | {s['idle_min'] / 60:.1f} | "
            f"{','.join(w['path'].name for w in s['owned']) or '-'} | {', '.join(keep) or '-'} |"
            for s, keep, outcome in seen
            if s["status"] in ("idle", "shell") and s["idle_min"] >= hours * 60 and not s["claims"]
            and not outcome.startswith("reaped")
            and not any(fnmatch.fnmatch(n, p) for p in names for n in (s["tmux"], s["name"]) if n)]
    head = ["| tmux | session | status | idle h | worktrees | still kept by |", "|---|---|---|---|---|---|"]
    body = [*head, *rows] if rows else ["none"]
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now))
    out = Path(os.path.expanduser(cfg["IDLE_LIST_FILE"]))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join([f"# idle sessions {stamp}", "", f"idle >= {cfg['IDLE_LIST_HOURS']} h, no claimed issue", "",
                              *body]) + "\n")


def waiting_re(cfg):
    extra = cfg.get("WAITING_EXTRA", "")
    return re.compile(WAITING_RE.pattern + ("|" + extra if extra else ""), re.I)


def decide(s, cfg, now=None):
    """Return the list of reasons that keep the session; empty means reap."""
    keep = _decide(s, cfg, now)
    # EL-T2520: an alarm with open work is FALSE_WAITING (report-only; never closed): the continue path fires on it.
    if said_waiting(s) and s["status"] == "idle":
        extra = waiting_keeps(s, cfg, now if now is not None else time.time()) if cfg.get("DONE_GRACE") == "shadow" else []
        work = [k for k in keep + extra if k.startswith(FALSE_WAITING)]
        if work:
            s["false_waiting"] = sorted(set(work))
    # EL-T2512: the same second decide under DONE_GRACE=apply, for a session that said it is done (the idle wait
    # alone keeps it) or ends on an alarm (EL-T2520: idle or claim-unknown keeps it).
    if (keep and cfg.get("DONE_GRACE") == "shadow"
            and ((said_done(s) and any(k.startswith("idle:") for k in keep))
                 or (said_waiting(s) and all(k.startswith(("idle:", "claim-unknown")) for k in keep)))):
        try:
            s["done_grace_shadow"] = not _decide(dict(s), dict(cfg, DONE_GRACE="apply"), now)
        except Exception as e:  # a report-only trial must not turn a kept session into an error
            s["done_grace_error"] = f"{type(e).__name__}: {e}"
    # stima-api #7001: the same second decide under ORACLE_NOT_MINE=apply, for a session kept only by claims the oracle
    # cannot place (`issue-unknown`, a check-by it reads as open). Nothing else changes.
    # stima-api#12377: a session with no branch claim is a candidate too when a card it holds by comment keeps it
    # (`check-by-`, held_gate()); its held cards are named in the shadow, and a close never releases them.
    if (keep and cfg.get("ORACLE_NOT_MINE") == "shadow"
            and (s["claims"] and any(k.startswith(("issue-unknown:", "check-by-")) for k in keep)
                 or not s["claims"] and any(k.startswith("check-by-") for k in keep))):
        trial = dict(s, oracle_not_mine={})
        try:
            if not _decide(trial, dict(cfg, ORACLE_NOT_MINE="apply"), now) and trial["oracle_not_mine"]:
                s["oracle_not_mine_shadow"] = dict(trial["oracle_not_mine"])
        except Exception as e:  # a report-only trial must not turn a kept session into an error
            s["oracle_not_mine_error"] = f"{type(e).__name__}: {e}"
    return done_release_keeps(s, cfg, state_keeps(s, cfg, keep, now), now)


# Keep reasons the session's state (session_state.py, stima-api #7061) may answer. A DONE state releases a session
# kept only by these, and only when every gate the reaper's own close paths apply also passes (state_gates()). Every
# other reason still keeps it: protected, never-kill, vim-mode, not-foreground, a subagent, a shell, a loop or
# scheduled task, a child process, a stall mark, a handoff, a question to a person (`waiting`), a step the oracle says
# is its own (`owed-step:`), uncommitted or unpushed work.
STATE_SOFT = ("claim-unknown", "issue-unknown:", "issue-open:", "check-by-", "open-pr", "alarm-passed",
              "named-claim:")
# Each shadow source has its own clean-round counter and flips only its own flag (stima-api #7061 review, finding 9).
# stima-api#11279: DONE_GRACE, BARE_TMUX and BG_STOP had no counter, so nothing could ever promote them. The first three
# are kept sessions (keyed by session id); BARE_TMUX (tmux session id) and BG_STOP (daemon short id) are passed in.
SHADOW_SOURCES = ("STATE_DONE", "ORACLE_NOT_MINE", "DONE_GRACE", "DONE_RELEASE", "BARE_TMUX", "BG_STOP",
                  "BG_IDLE_WORKING")
# stima-api#12383: a not-mine candidate stays idle until its check-by by design, so a clean streak verifies nothing
# stima-api#12453: DONE_RELEASE closes sessions whose check-by wakes them later, so a clean streak proves no more; both are
# counted and reported, and promoted by a pull request only
# stima-api#14336: MEM_RECYCLE has no clean-round counter (a candidate is idle by design, so a streak proves nothing); it is
# listed here so that nothing but a pull request moves it to apply
PR_ONLY_SOURCES = ("ORACLE_NOT_MINE", "DONE_RELEASE", "BG_IDLE_WORKING", "MEM_RECYCLE")
EXTERNAL_SOURCES = ("BARE_TMUX", "BG_STOP", "BG_IDLE_WORKING")
ROUND_MIN_SECONDS = 25 * 60  # a round counts only this long after the last counted one (launchd runs every 30 min)
ROUND_MIN_SESSIONS = 3  # distinct candidate sessions a streak must have seen before its flag flips


def state_column(s):
    """"STATE_DONE" when the session's state is DONE, else ""."""
    st = s.get("state")
    return "STATE_DONE" if isinstance(st, dict) and st.get("state") == "DONE" else ""


def never_close(s, cfg):
    names = [n for n in (s.get("tmux"), s.get("name")) if n]
    return name_hit(never_patterns(cfg), names)


def state_gates(s, cfg, keep, now):
    """Why a DONE state may not release this session, or "" when every existing gate passes. The gates are the
    reaper's own, called, not copied: for a claim-less session none (it is released only by its own `SESSION-DONE:` line,
    which decide() reads; the inbox DONE header that used to release it is gone, stima-api #7079), claim_class() under ORACLE_NOT_MINE=apply for each claim (NEVER_CLOSE, a stop
    with a check-by not CLEAR, a wait not bound to this session), and shadow_verdict()'s BLOCKED:#N."""
    if never_close(s, cfg):
        return "never-close"
    if not s["claims"]:
        return "no-claim"
    else:
        trial = dict(s, oracle_not_mine={})
        mine = [w["marker"] for w in s["owned"] if w.get("marker")]
        trial_cfg = dict(cfg, ORACLE_NOT_MINE="apply")
        for r, n in s["claims"]:
            cls = claim_class(oracle_brief(r, n, cfg, now), r, n, trial, now, mine, trial_cfg)[0]
            if cls != "ended":
                return f"claim #{n}: {cls}"
        # stima-api#12205: a held card's check-by (held_gate()) is a soft keep, but its session is still the claimant
        # an unread one (held_gate() did not run) keeps it too (review I3)
        if "held_states" not in s or any(st != "CLEAR" for st in s["held_states"]):
            return "held-check-by"
    blocked = shadow_verdict(s, cfg, keep, now)["blocked"]
    if blocked:
        return "blocked:" + ",".join(f"#{n}" for n in blocked)
    return ""


def state_keeps(s, cfg, keep, now=None):
    """`keep` after the state. A DONE session kept only by STATE_SOFT reasons, which passes every state_gates() gate,
    closes under STATE_DONE=apply and is a `would-close` row (s["state_shadow"]) under `shadow`. An applied close keeps
    every claim (a not-mine comment, no release) unless the oracle says the issue is closed, so the dispatcher can
    resume the session at its next step. Any error keeps the session (s["state_error"])."""
    try:
        if not state_column(s) or not keep or any(not k.startswith(STATE_SOFT) for k in keep):
            return keep
        mode = cfg.get("STATE_DONE", DEFAULTS["STATE_DONE"])
        if mode not in ("apply", "shadow"):
            return keep
        held = state_gates(s, cfg, keep, now if now is not None else time.time())
        if held:
            s["state_held"] = held
            return keep
        if mode == "shadow":
            s["state_shadow"] = "STATE_DONE"
            return keep
        refs = {str(n) for _, n in s.get("claims") or ()}
        notes = {str(c["issue"]): _cell(f"state DONE: {c.get('oracle_step') or 'unread'}", 120)
                 for c in s["state"]["claims"] if str(c["issue"]) in refs and c.get("oracle_step") != "closed"}
        s.setdefault("oracle_not_mine", {}).update(notes)
        s["state_close"] = "STATE_DONE"
        return []
    except Exception as e:  # the state can only release a session; failing to judge it keeps it
        s.pop("state_shadow", None)
        s.pop("state_close", None)
        s["state_error"] = f"{type(e).__name__}: {e}"[:200]
        return keep


# stima-api#12453: the keeps a done session may be released through, and the only ones: `idle:` (the grace replaces the
# idle wait), `check-by-open` (only once every held card is proven this session's own wait, done_release_held()) and
# `waiting-keyword` (only once waiting_keyword_keeps() finds nothing). A `waiting` keep always keeps: _decide() gives it
# for a question on the pane or a WAITING_RE hit outside the SESSION-DONE lines, both a person's turn. Every other keep
# stands, every unknown included (`check-by-unknown`, `card-unknown:`, `held-unknown:`, `open-pr-unknown:`,
# `unchecked:`), as do uncommitted:, unpushed:, shell-child, loop-pending, scheduled-task, subagent-active, status:,
# transcript-unread, owed-step:, card-open:, open-pr:, protected, never-close:, never-kill:, routed: and handoff-...
DONE_RELEASE_SOFT = ("idle:", "check-by-open", "waiting-keyword")
DONE_RELEASE_NOTE = "done release: SESSION-DONE with nothing of its own open; its check-by wakes a session"
QUESTION_ENDS = ("?", "？")
QUESTION_CLOSERS = " \t\r*_`)）\"'”’」』"


def done_question(s):
    """`question:<the line's first 40 characters, control characters removed>` for the first line of the newest reply
    that asks a person something, else "" (stima-api#12453 Q1: a done reply that asks a question contradicts itself, so
    it keeps). A line asks when it ends on `?` or `？` once trailing whitespace and closing markdown (`*`, `_`, a
    backtick, a parenthesis, a quote) are stripped. The SESSION-DONE line itself and the lines of a fenced code block
    (``` or ~~~) never count."""
    fenced = False
    for ln in (s.get("last_text") or "").splitlines():
        if ln.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or DONE_RE.match(ln) or not ln.rstrip(QUESTION_CLOSERS).endswith(QUESTION_ENDS):
            continue
        return "question:" + "".join(ch for ch in ln.strip() if unicodedata.category(ch) != "Cc")[:40]
    return ""


def waiting_keyword_keeps(s, cfg):
    """Why a `waiting-keyword` reply (it states open work beside the keyword) keeps a done session, else []
    (stima-api#12453). The reply names at least one `#N` (`named-none`); each named number reads CLOSED or MERGED from
    the issue states this run already read (`named-open:#N`, `named-unknown:#N`; one no read of this run covered is
    `named-unread:#N`, never a new read: the sweep reads every claimed card, so the session's own cards are there); no
    pull request is open or unknown on its branches (open_prs()); and the open pull request search on the named numbers
    (named_pr_search(), the first NAMED_PR_LOOKUPS of them) finds none, with every search answered (`open-pr-unknown:#N`
    for a failed one or one past the cap)."""
    repo = cfg.get("CHECKBY_REPO") or ""
    named = list(dict.fromkeys(NAMED_RE.findall(s.get("last_text") or "")))
    if not named or not repo:
        return ["named-none"]
    keep = []
    for n in named:
        state = issue_state(repo, n) if (repo, n) in _issue_cache else None
        if state not in ("CLOSED", "MERGED"):
            keep.append(f"named-{'unread' if state is None else 'open' if state == 'OPEN' else 'unknown'}:#{n}")
    if keep:
        return keep
    keep = [k for k in open_prs(s) if k.startswith(("open-pr:", "open-pr-unknown:"))]
    if keep:
        return keep
    hits, failed = named_pr_search(repo, named[:NAMED_PR_LOOKUPS])
    return hits + [f"open-pr-unknown:#{n}" for n in (*failed, *named[NAMED_PR_LOOKUPS:])]


def done_release_held(s, cfg, keep, at):
    """(why the session stays, the cards a close comments on) for a done session every cheap gate of
    done_release_keeps() passed; `why` empty means it may be released. In this order, stopping at the first that keeps:
    every branch claim's card reads closed, released or none (`card-open:#N`, `card-unknown:#N`); the cwd, when it is
    not a worktree the session owns, has no uncommitted, unpushed or unchecked work (worktree_state(), as
    waiting_keeps() and shadow_verdict() read it); a `waiting-keyword` keep (the reply states open work) passes
    waiting_keyword_keeps(); and the held cards, judged by held_gate() on a copy with its OPEN cards under the
    ORACLE_NOT_MINE=apply judgement whatever the conf says (stima-api#12383: an open card ends only on proof that the
    wait is this session's own) and its CLEAR cards under the conf's (`open_apply`), leave no keep and no card unread
    (`held-unread:`; since Q2 every early end of the read also leaves a held_gate() keep, so this is a second line
    that no known read reaches). An
    UNKNOWN in the read is always a held_gate() keep (`check-by-open` or `check-by-unknown`). The held search is the
    sweep's own (held_search(): none when held_gate() already ran on the session, else one). First of all, before any
    read: a line of the reply that asks a person something keeps it (done_question(), `question:`)."""
    question = done_question(s)
    if question:
        return [question], {}
    for r, n in s["claims"]:
        card = claim_card_state(r, n, s["sid"], cfg)
        if card not in ("closed", "released", "none"):
            return [f"card-{card}:#{n}"], {}
    cwd = s.get("cwd")
    if cwd and not any(str(w["path"]) == cwd for w in s["owned"]):
        dirty = [k for k in worktree_state({"path": Path(cwd)}, cfg) if k.startswith(("uncommitted:", "unpushed:",
                                                                                         "unchecked:"))]
        if dirty:
            return dirty, {}
    if "waiting-keyword" in keep:
        named = waiting_keyword_keeps(s, cfg)
        if named:
            return named, {}
    trial = dict(s, oracle_not_mine={}, _held=held_copy(held_search(s, cfg, at)))
    trial.pop("held_states", None)
    trial.pop("held_cards", None)
    extra = held_gate(trial, cfg, at, [w["marker"] for w in s["owned"] if w.get("marker")], open_apply=True)
    states, found, resume, left = trial["_held"]
    if extra:
        return extra, {}
    if resume[0] or left:
        return ["held-unread:" + (",".join(f"#{n}" for n in left) or "resume")], {}
    cards = {n: DONE_RELEASE_NOTE for n in found}
    cards.update(trial.get("held_cards") or {})
    return [], cards


def done_release_keeps(s, cfg, keep, now=None):
    """`keep` after DONE_RELEASE (stima-api#12453). A candidate is a session that meets every one of these:
    - the conf's DONE_RELEASE is `shadow` or `apply` and something keeps the session;
    - an interactive session, idle at least DONE_RELEASE_MINUTES;
    - its newest reply, written after its last prompt, ends on a `SESSION-DONE:` line (DONE_RE; `SESSION-STATE:
      IDLE_NO_WORK` is not one);
    - not a name the floor, NEVER_CLOSE or PROTECT holds (decide() already keeps one as `protected` or
      `never-close:<name>`; the gate checks again), no `BLOCKED:#N` in the reply, its transcript on disk (the
      dispatcher resumes it from there);
    - every keep is `idle:`, `check-by-open` or `waiting-keyword` (DONE_RELEASE_SOFT; a `waiting` keep always keeps);
    - done_release_held() leaves nothing: no question in the reply (done_question()); branch cards closed, released or
      none; a clean cwd; for `waiting-keyword`
      at least one named `#N`, every named one closed or merged in this run's reads, and no open or unknown pull
      request; the held cards all read to the end, none UNKNOWN, each OPEN one proven this session's own wait with
      no due check (ORACLE_NOT_MINE's judgement, applied to the OPEN cards in every mode) and each CLEAR one ended
      under the conf's own ORACLE_NOT_MINE, as decide() judges it past IDLE_MINUTES.
    The same function decides in both modes: `apply` clears the keeps and puts the held cards in s["held_cards"], so
    the close comments on them not-mine and never releases them; `shadow` records the same verdict in
    s["done_release_shadow"]. A done session it keeps has the reason in s["done_release_held"]: the gate by name
    (`grace:`, `blocked-in-reply`, `no-transcript`) or done_release_held()'s; a hard keep or a held name is its own reason. Any error keeps the session
    (s["done_release_error"]). The mode is promoted to `apply` by a pull request only (PR_ONLY_SOURCES)."""
    mode = cfg.get("DONE_RELEASE", DEFAULTS["DONE_RELEASE"])
    if mode not in ("shadow", "apply") or not keep:
        return keep
    try:
        at = now if now is not None else time.time()
        minutes = float(cfg.get("DONE_RELEASE_MINUTES") or DEFAULTS["DONE_RELEASE_MINUTES"])
        names = [n for n in (s.get("tmux"), s.get("name")) if n]
        if (s.get("kind") == "bg" or s["status"] != "idle" or not _ends_on(s, DONE_RE) or never_close(s, cfg)
                or protected(cfg, *names) or not all(k.startswith(DONE_RELEASE_SOFT) for k in keep)):
            return keep  # the keeps themselves say why
        gate = (f"grace:{s['idle_min']:.0f}<{minutes:.0f}min" if s["idle_min"] < minutes
                else "blocked-in-reply" if BLOCKED_RE.search(s["last_text"])
                else "no-transcript" if not transcript_path(s["sid"]) else "")
        if gate:  # a done session with only soft keeps: the gate that kept it out, for its report and done_held rows
            s["done_release_held"] = [gate]
            return keep
        why, cards = done_release_held(s, cfg, keep, at)
        if why:
            s["done_release_held"] = why
            return keep
        info = {"overrode": list(keep), "cards": cards}
        if mode == "shadow":
            s["done_release_shadow"] = info
            return keep
        s["held_cards"] = cards
        s["done_release_close"] = info
        return []
    except Exception as e:  # the release can only close a session; failing to judge it keeps it
        s.pop("done_release_shadow", None)
        s.pop("done_release_close", None)
        s["done_release_error"] = f"{type(e).__name__}: {e}"[:200]
        return keep


def state_dir(cfg):
    return Path(os.path.expanduser(cfg["STATE_DIR"])) if cfg.get("STATE_DIR") else HOME / ".cc-reaper" / "state"


def live_config(config_path):
    """True when `config_path` is the reaper's live policy file, CONFIG."""
    try:
        return Path(os.path.expanduser(str(config_path))).resolve() == Path(CONFIG).expanduser().resolve()
    except (OSError, RuntimeError):
        return False


def state_file(cfg, live, ss):
    """Where this run writes sessions.json (`ss` is session_state), or None. Only a run on the live CONFIG with no
    threshold override (`live`) writes the file readers act on; any other run (a preview on a copied config,
    --idle-minutes) writes under its own STATE_DIR, and nowhere when that is unset or is the live directory."""
    if live:
        return ss.default_path(state_dir(cfg))
    if not cfg.get("STATE_DIR"):
        return None
    own = state_dir(cfg) / "sessions.json"
    return None if is_live_state_path(own, ss) else own


def is_live_state_path(path, ss):
    """True when `path` is a sessions.json readers act on (or cannot be resolved), so a non-live run must not write it."""
    lives = {ss.default_path(), HOME / ".cc-reaper" / "state" / "sessions.json"}
    try:
        lives.add(ss.default_path(state_dir(load_config(CONFIG))))
    except Exception:
        pass
    try:
        return Path(path).expanduser().resolve() in {Path(p).expanduser().resolve() for p in lives}
    except (OSError, RuntimeError):
        return True


def load_session_state():
    """session_state.py beside this file, or (None, why): a reaper installed without it decides as before #7061."""
    try:
        path = Path(__file__).resolve().with_name("session_state.py")
        spec = importlib.util.spec_from_file_location("session_state", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


STATE_ROWS = []  # the records of the last produce_state(), for the report
STATE_WRITTEN = []  # the sessions.json the last produce_state() wrote (stima-api#12453: done_held is added to it)


def produce_state(cfg, gathered, now, sdir, live=False):
    """Judge every gathered session (bg ones a pane does not attach to included) with session_state.py, attach each
    record as s["state"] for decide(), and write sessions.json where state_file() says. Returns report notes."""
    STATE_ROWS.clear()
    STATE_WRITTEN.clear()
    ss, why = load_session_state()
    if not ss:
        return [f"session_state unavailable ({why}): every session decided without a state"]
    records = ss.judge_all(types.SimpleNamespace(**globals()), gathered, cfg, now, int(cfg.get("PREFETCH_WORKERS", "8")),
                           deadline=oracle_deadline(cfg))
    for s, rec in zip(gathered, records):
        s["state"] = rec
    STATE_ROWS.extend(records)
    unjudged = [{"label": label, "why": why} for label, why, live_ in SKIPPED if live_ and why != "kind:bg"]
    for label, why, live_ in SKIPPED:
        i = SKIPPED_INFO.get(label)
        if live_ and why == "gather-budget" and i:
            records.append({"name": i["name"], "tmux": i["tmux"], "sid": i["full_sid"], "pid": i["pid"],
                            "kind": "interactive", "status": i["status"], "status_at": None, "idle_min": None,
                            "claims": [], "worktrees": [], "bg_work": [], "state": "UNKNOWN", "reasons": [why]})
    out = state_file(cfg, live, ss)
    if out is None:
        return ["sessions.json not written: not the live config with its own threshold, and no STATE_DIR of its own"]
    ss.write(ss.document(records, now, unjudged), out)
    STATE_WRITTEN.append(out)
    return [] if live else [f"sessions.json written to {out} (not the live file: not the live config, or a threshold "
                            "override)"]


def state_table():
    rows = [f"| {_cell(x['name'], 60)} | `{x['sid'][:8]}` | {x['kind']} | {x['status']} {x['idle_min']:.0f}m | "
            f"{x['state']} | {_cell(', '.join(x['reasons']), 300) or '-'} |" for x in STATE_ROWS]
    return ["| session | id | kind | status idle | state | why |", "|---|---|---|---|---|---|", *rows] if rows else []


def rounds_path(sdir, config_path):
    """The clean-round counter of one policy file: keyed by the sha256 of its resolved path, so a copied config never
    shares the live counter."""
    key = hashlib.sha256(str(Path(os.path.expanduser(str(config_path))).resolve()).encode()).hexdigest()[:12]
    return sdir / f"state-shadow-rounds-{key}.json"


def round_refused(cfg, config_path, idle_override):
    """Why this sweep counts no shadow round, or "" when it may: only the live CONFIG, at APPLY=1, with no
    --idle-minutes, counts."""
    if not live_config(config_path):
        return f"{config_path} is not the live config {CONFIG}"
    if cfg.get("APPLY") != "1":
        return "APPLY is not 1"
    if idle_override:
        return "--idle-minutes overrides the threshold"
    return ""


def _source_hit(s, src):
    if src == "STATE_DONE":
        return s.get("state_shadow") == "STATE_DONE"
    if src == "DONE_GRACE":
        return bool(s.get("done_grace_shadow"))
    if src == "DONE_RELEASE":
        return bool(s.get("done_release_shadow"))
    return bool(s.get("oracle_not_mine_shadow"))


def _active_mark(s):
    """What a later round compares to tell whether a candidate was used: the effective activity time (stima-api#11279:
    a /rename moves statusUpdatedAt and is not use), else statusUpdatedAt for a record that has none."""
    return s.get("active_at", s.get("status_at"))


INTERNAL_SOURCES = tuple(c for c in SHADOW_SOURCES if c not in EXTERNAL_SOURCES)
SOURCE_ERROR = {"STATE_DONE": "state_error", "DONE_GRACE": "done_grace_error", "ORACLE_NOT_MINE": "oracle_not_mine_error",
                "DONE_RELEASE": "done_release_error"}
STATE_UNJUDGED = ("round-deadline", "judge-timeout", "brief-unread-in-this-run")


def evaluation_gaps(swept, state_on, seen):
    """{source: why} for the sweep's own shadow sources (STATE_DONE, ORACLE_NOT_MINE, DONE_GRACE, DONE_RELEASE) this round
    did not evaluate: the sweep aborted or had no state, a session was left unjudged (run budget, gather budget, an oracle
    read not started, a transcript not read to its end), a decide() failed, or the path itself reported an error
    (stima-api#11279). A source in it counts no round and loses no streak. BARE_TMUX and BG_STOP read their own
    candidates after the sweep and answer for themselves (shadow_rounds() skips one it could not read)."""
    why = ""
    if not swept:
        why = "the sweep aborted"
    elif not state_on:
        why = "no session state this round"
    elif any(w == "gather-budget" for _, w, live in SKIPPED if live):
        why = "a live session was not gathered in time"
    elif ORACLE_SKIPPED[0]:
        why = f"{ORACLE_SKIPPED[0]} oracle read(s) not started in time"
    else:
        for s, keep, outcome in seen:
            if "unjudged:run-budget" in (keep or ()):
                why = "a session was left unjudged by the run budget"
            elif outcome == "error":
                why = f"deciding {s.get('tmux')} failed"
            elif s.get("scan_unread"):
                why = f"the transcript of {s.get('tmux')} was not read to its end"
            if why:
                break
    out = {c: why for c in INTERNAL_SOURCES} if why else {}
    for col, key in SOURCE_ERROR.items():
        if col not in out and any(s.get(key) for s, _, _ in seen):
            out[col] = f"{key.replace('_', ' ')} on a session"
    if "STATE_DONE" not in out:
        bad = [r for r in STATE_ROWS if r.get("state") == "UNKNOWN" and any(
            x in STATE_UNJUDGED or str(x).startswith("error:") for x in r.get("reasons") or ())]
        if bad:
            out["STATE_DONE"] = f"{len(bad)} session state(s) could not be judged"
    return out


def shadow_rounds(cfg, config_path, seen, sdir, now, idle_override=False, external=None, gaps=None):
    """The clean-round counter of each SHADOW_SOURCES flag still at `shadow` (SCRIPT-SAFE-RULE, stima-api #7061).

    A round counts only on the live CONFIG at APPLY=1 with no --idle-minutes (round_refused()), and only
    ROUND_MIN_SECONDS after the last counted round. Each source keeps its own counter: its would-close set is the kept
    sessions it would close under `apply` (STATE_DONE: the state's DONE with every gate passing; ORACLE_NOT_MINE: the
    #7001 trial). The next counted round checks them: a session still there whose
    status changed (busy, or a newer statusUpdatedAt) is a miss, and a miss resets that source's streak; a round with
    no miss counts clean, whether or not the previous set had a candidate (stima-api#11279: DONE_GRACE and STATE_DONE
    have none most rounds, and a path that never counted never promoted), once the source has a snapshot to verify;
    a session gone counts nothing against it. A source `gaps` names ({source: why}) was not evaluated this round (the
    sweep aborted, a session went unjudged, an error in that path): it counts nothing and resets nothing, and its
    snapshot stays what the last evaluated round left. At SHADOW_CLEAN_ROUNDS clean rounds in a row, as many of them
    verifying a non-empty snapshot (an empty round advances neither that count nor resets it), that saw at least
    ROUND_MIN_SESSIONS distinct sessions (so quiet rounds alone never promote), the sweep appends `<FLAG>=apply` to
    the live policy file and says so in the report. Returns report lines."""
    refused = round_refused(cfg, config_path, idle_override)
    if refused:
        return [f"- no shadow round counted: {refused}"]
    path = rounds_path(sdir, config_path)
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("shape")
    except (OSError, ValueError):
        data = {}
    last_at = data.get("_last_round_at")
    if isinstance(last_at, (int, float)) and now - last_at < ROUND_MIN_SECONDS:
        return [f"- no shadow round counted: {(now - last_at) / 60:.0f} min since the last counted round "
                f"(needs {ROUND_MIN_SECONDS // 60})"]
    need = int(cfg.get("SHADOW_CLEAN_ROUNDS") or 5)
    current = {s["sid"]: s for s, _, _ in seen}
    external, gaps, counted = external or {}, gaps or {}, False
    lines, stamp = [], time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now))
    for col in SHADOW_SOURCES:
        if cfg.get(col, DEFAULTS.get(col, "shadow")) != "shadow":
            continue
        if col in EXTERNAL_SOURCES and (col not in external or None in external[col]):
            lines.append(f"- {col}=shadow: no round counted: its candidates could not be read this run")
            continue
        if gaps.get(col):
            lines.append(f"- {col}=shadow: no round counted: not evaluated this round ({gaps[col]})")
            continue
        counted = True
        c = data.get(col) if isinstance(data.get(col), dict) else {}
        data[col] = c
        baseline = "last" in c  # a first round has no earlier snapshot to verify
        prev, misses = c.get("last") or {}, []
        if col in EXTERNAL_SOURCES:
            # BARE_TMUX / BG_STOP (stima-api#11279): {key: name} of this round's candidates and the keys alive now. A
            # candidate still alive but no longer one (a tmux attached or written to, a background job working again)
            # was in use after it was called finished: a miss. One gone counts nothing against the path.
            ext_would, alive = external[col]
            for key, was in prev.items():
                if key in alive and key not in ext_would:
                    misses.append({"at": stamp, "sid": str(key)[:12], "name": was.get("name"),
                                   "was": "candidate", "now": "in use"})
        for sid, was in ({} if col in EXTERNAL_SOURCES else prev).items():
            s = current.get(sid)
            if s and (s["status"] != "idle" or _active_mark(s) != was.get("active_at", was.get("status_at"))):
                misses.append({"at": stamp, "sid": sid[:8], "name": was.get("name"),
                               "was": f"idle {was.get('idle_min')}m", "now": f"{s['status']} {s['idle_min']:.0f}m"})
        if misses:
            c["streak"], c["verified"], c["sessions"] = 0, 0, []
            c["misses"] = (c.get("misses") or [])[-50:] + misses
        elif baseline:
            c["streak"] = int(c.get("streak") or 0) + 1
            c["verified"] = int(c.get("verified") or 0) + (1 if prev else 0)
            c["sessions"] = sorted(set(c.get("sessions") or ()) | set(prev))
        would = {}
        if col in EXTERNAL_SOURCES:
            would = {str(k): {"name": n} for k, n in external[col][0].items()}
        for s, keep, outcome in ([] if col in EXTERNAL_SOURCES else seen):
            if _source_hit(s, col) and keep and outcome != "error":
                would[s["sid"]] = {"name": s["tmux"], "status_at": s.get("status_at"), "active_at": _active_mark(s),
                                   "idle_min": round(s["idle_min"])}
        c["last"] = would
        streak, distinct = int(c.get("streak") or 0), len(c.get("sessions") or ())
        missed = "; ".join(f"{m['name']} ({m['was']} -> {m['now']})" for m in misses) or "none"
        lines.append(f"- {col}=shadow: {streak}/{need} clean rounds, {distinct} distinct sessions "
                     f"(needs {ROUND_MIN_SESSIONS}); candidates now: "
                     f"{', '.join(v['name'] for v in would.values()) or 'none'}; misses this round: {missed}"
                     + ("; promoted by a pull request only" if col in PR_ONLY_SOURCES else ""))
        if col not in PR_ONLY_SOURCES and streak >= need and int(c.get("verified") or 0) >= need and distinct >= ROUND_MIN_SESSIONS \
                and not c.get("flipped_at"):
            try:
                with open(config_path, "a") as fh:
                    fh.write(f"\n# stima-api #7061: written by session-reaper {stamp} after {streak} clean shadow "
                             f"rounds over {distinct} sessions ({len(c.get('misses') or [])} misses before them; "
                             f"list: {path})\n{col}=apply\n")
                c["flipped_at"] = stamp
                lines.append(f"- FLIP: {col}=apply written to {config_path} after {streak} clean rounds")
            except OSError as e:
                lines.append(f"- FLIP of {col} not written to {config_path}: {e}")
    if not counted:  # nothing was evaluated: the round clock and the counters stay as they were
        return lines
    data["_last_round_at"] = now
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, path)
    return lines


def read_routes(cfg):
    """The dispatcher's routes as {issue: (session, at)}; nothing readable gives {}. Read once per pass."""
    try:
        entries = list(json.loads(Path(os.path.expanduser(cfg["DISPATCH_FILE"])).read_text())["routes"].items())
    except Exception:  # any unreadable shape (a deeply nested file raises RecursionError): this rule keeps nothing
        return {}
    out = {}
    for n, r in entries:
        try:
            if isinstance(r["session"], str) and isinstance(r["at"], (int, float)) and math.isfinite(r["at"]):
                out[str(n)] = (r["session"], float(r["at"]))
        except Exception:  # one bad entry (a huge time raises OverflowError) does not hide the others
            pass
    return out


def routed(cfg, tmux, now):
    """`routed:#N` for the newest route to this tmux session younger than DISPATCH_KEEP_MINUTES (one dated more than
    5 minutes ahead is a bad clock and is ignored)."""
    routes = cfg["_routes"] if "_routes" in cfg else read_routes(cfg)
    ages = [(at, n) for n, (name, at) in routes.items()
            if name == tmux and -300 <= now - at < float(cfg["DISPATCH_KEEP_MINUTES"]) * 60]
    return f"routed:#{max(ages)[1]}" if ages else ""


def _ends_on(s, rx, window=1):
    """The reply that ends the transcript, written after the last prompt, has a bare `rx` line among its last `window`
    non-blank lines (1: the last one), outside a code fence (``` or ~~~) and not in an indented (4 spaces or a tab)
    code block."""
    lines = [ln for ln in (s.get("last_text") or "").splitlines() if ln.strip()]
    tail = lines[-window:]
    fenced = sum(ln.lstrip().startswith(("```", "~~~")) for ln in lines[:len(lines) - len(tail)]) % 2
    return (not fenced and not any(ln.lstrip().startswith(("```", "~~~")) for ln in tail)
            and any(rx.match(ln) and not ln.startswith(("    ", "\t")) for ln in tail)
            and (s.get("text_at") or 0) > (s.get("prompt_at") or 0))


def said_done(s):
    """The newest assistant text says the session is done, and nobody prompted it since (EL-T2512)."""
    return _ends_on(s, GRACE_RE)


def said_waiting(s):
    """The newest reply ends on `SESSION-STATE: WAITING_UNTIL=<iso>` and does not also say it is done (EL-T2520)."""
    return not said_done(s) and _ends_on(s, WAIT_RE, window=3)


def waiting_keeps(s, cfg, now):
    """What keeps an alarm from being pure (EL-T2520): it stands in for claim-unknown, so it carries the gates the claim-less
    close paths use (no child process, not NEVER_CLOSE, a clean cwd, no named claim) and adds the alarm's own: unread or past, an open PR, no worktree to read PRs from."""
    m = next((WAIT_RE.match(ln) for ln in reversed((s.get("last_text") or "").splitlines()) if WAIT_RE.match(ln)), None)
    try:
        due = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M")) if m else 0
    except ValueError:
        due = 0
    keep = [] if due > now else ["alarm-passed"]  # nothing wakes a claim-less session whose alarm has passed
    if s.get("descendants") != 0:
        keep.append("child-process")
    names = [n for n in (s["tmux"], s.get("name")) if n]
    if name_hit(never_patterns(cfg), names):
        keep.append("never-close")
    cwd = s.get("cwd")
    if cwd and not any(str(w["path"]) == cwd for w in s["owned"]):
        keep.extend(worktree_state({"path": Path(cwd)}, cfg))
    named = oracle_claims(s, cfg, now) if not s["claims"] else []
    if named:
        keep.append("named-claim:" + ",".join(f"#{n}" for _, n in named))
    keep.extend(open_prs(s) if s["owned"] else named_open_prs(s, cfg))
    return keep


_pr_cache = {}


def open_prs(s):
    """Keep reasons for open pull requests on the branches of the session's own worktrees: `open-pr:<repo>#N`, or
    `open-pr-unknown:<branch>` when GitHub cannot say (kept)."""
    out = []
    for w in s["owned"]:
        repo, branch = gh_repo(w["repo"]), w.get("branch") or ""
        if branch in ("main", "master"):
            continue
        if not branch or re.fullmatch(r"[0-9a-f]{7,40}", branch):  # detached HEAD: no branch to ask about
            out.append(f"open-pr-unknown:{w['path'].name if w.get('path') else branch}")
            continue
        key = (repo, branch)
        if key not in _pr_cache:
            rc, txt = run(["gh", "pr", "list", "-R", repo, "--head", branch, "--state", "open",
                           "--json", "number", "-q", ".[].number"], 30) if repo else (1, "")
            _pr_cache[key] = txt.split() if rc == 0 else None
        nums = _pr_cache[key]
        out += [f"open-pr-unknown:{branch}"] if nums is None else [f"open-pr:{repo}#{n}" for n in nums]
    return out


NAMED_PR_LOOKUPS = 5  # `gh pr list` calls a worktree-less session may cost per run (the first issues it names)


def named_open_prs(s, cfg, limit=NAMED_PR_LOOKUPS):
    """Open pull requests of a session that owns no worktree (it works in the primary checkout): search the repo for
    the issues the session names (`#N` in its name or last text, the first `limit` of them) and return
    `open-pr:<repo>#N` per hit, so the reason names the PR. `open-pr-unknown:no-worktree` stays when nothing is
    named, when no lookup finds a PR, when a lookup fails (alongside any hit another lookup found), or when there is
    no repo to ask."""
    repo = cfg.get("CHECKBY_REPO") or ""
    named = []
    for n in NAMED_RE.findall(f"{s.get('name') or ''}\n{s.get('last_text') or ''}"):
        if n not in named:
            named.append(n)
    if not named or not repo:
        return ["open-pr-unknown:no-worktree"]
    hits, failed = named_pr_search(repo, named[:limit])
    # ponytail: no hit keeps the unknown label, so this change never opens a new close path; a PR on an issue the
    # session does not name stays invisible here
    return hits + (["open-pr-unknown:no-worktree"] if failed or not hits else [])


def named_pr_search(repo, named):
    """(`open-pr:<repo>#N` per open pull request whose title or body names one of `named`, the numbers whose search
    failed): one `gh pr list --search` per number and run, cached."""
    hits, failed = [], []
    for n in named:
        key = ("named", repo, n)
        if key not in _pr_cache:
            rc, txt = run(["gh", "pr", "list", "-R", repo, "--state", "open", "--search", f"{n} in:title,body",
                           "--json", "number,headRefName", "-q", ".[].number"], 30)
            _pr_cache[key] = txt.split() if rc == 0 else None
        nums = _pr_cache[key]
        if nums is None:
            failed.append(n)
        else:
            hits += [f"open-pr:{repo}#{num}" for num in nums if f"open-pr:{repo}#{num}" not in hits]
    return hits, failed


def idle_threshold(s, cfg):
    """Minutes a session must sit idle before it can close: IDLE_MINUTES, or DONE_GRACE_MINUTES when DONE_GRACE=apply
    and said_done(). The grace replaces only the idle wait; every other keep gate still applies."""
    idle = float(cfg["IDLE_MINUTES"])
    if cfg.get("DONE_GRACE") == "apply" and (said_done(s) or said_waiting(s)):
        return min(idle, float(cfg.get("DONE_GRACE_MINUTES") or idle))
    return idle


def _decide(s, cfg, now=None):
    # /exit on an attachment does not prove the detached job has stopped. Classification is the whole bg path.
    keep = ["kind:bg"] if s.get("kind") == "bg" else []
    if s.get("never_kill"):  # its process tree holds a pid on the never-kill list
        keep.append("never-kill:" + ",".join(str(p) for p in s["never_kill"]))
    if protected(cfg, s["tmux"], s["name"]):
        keep.append("protected")
    # stima-api#12453 Q3: a NEVER_CLOSE or floor name was skipped by some close paths only, so the idle reap closed one
    # nothing else kept; a keep here holds it on every path that reads decide()
    held_name = next((n for n in (s["tmux"], s.get("name")) if n and name_hit(never_patterns(cfg), [n])), None)
    if held_name:
        keep.append(f"never-close:{held_name}")
    if cfg.get("DISPATCH_FILE") and (route := routed(cfg, s["tmux"], now if now is not None else time.time())):
        keep.append(route)
    if not s.get("fg", True):
        keep.append("not-foreground")
    if s.get("vim"):
        keep.append("vim-mode")
    if s["status"] != "idle":
        keep.append(f"status:{s['status']}")
    elif s["idle_min"] < idle_threshold(s, cfg):
        keep.append(f"idle:{s['idle_min']:.0f}<{idle_threshold(s, cfg):g}min")
    if s["bg_shells"]:
        keep.append("shell-child")
    if s["loop"]:
        keep.append("loop-pending")
    if s.get("scan_unread"):  # the transcript was not read to its end: a wakeup or cron may be pending (stima-api#11279)
        keep.append("transcript-unread")
    if s["crons"] > 0 or s["scheduled"]:
        keep.append("scheduled-task")
    if s["asking"]:
        keep.append("waiting")
    elif waiting_re(cfg).search(DONE_RE.sub("", s["last_text"])):
        # The keyword alone counts for a session with no claim or a claim at a person step. Otherwise it
        # is only a hint: still kept (shadow, #6477), under a name the shadow verdict can tell apart. A SESSION-DONE
        # line beats that hint unless the reply still states live work (a check-by ahead, an open PR, `剩 #N`):
        # gtm-content sat `waiting-keyword` on a done reply (#6840 c). A wait on a person stays `waiting`.
        if not s["claims"] or person_step(s, cfg, now):
            keep.append("waiting")
        elif not (DONE_RE.search(s["last_text"]) and not live_work(s["last_text"], now if now is not None else time.time())):
            keep.append("waiting-keyword")
    if s.get("sub_active"):
        keep.append("subagent-active")
    if cfg["PROMPT_RE"] and re.search(cfg["PROMPT_RE"], s.get("screen_tail", ""), re.I):
        keep.append("handoff-pending:prompt")
    keep.extend("handoff-missing:" + os.path.basename(p) for p in missing_handoffs(cfg, s["last_text"]))
    done = bool(DONE_RE.search(s["last_text"]) or DONE_PHRASE_RE.search(s["last_text"]))
    if done:
        if s["status"] == "idle" and s["idle_min"] >= idle_threshold(s, cfg):
            # stima-api#11279: a done reply closes only once every claimed card reads back closed (or released by
            # this session); an open card keeps it, and one gh cannot read keeps it as unknown.
            for r, n in s["claims"]:
                card = claim_card_state(r, n, s["sid"], cfg)
                if card == "open":
                    keep.append(f"card-open:#{n}")
                elif card == "unknown":
                    keep.append(f"card-unknown:#{n}")
        if s["status"] == "idle" and s["idle_min"] >= idle_threshold(s, cfg) and cfg["CHECKBY_REPO"]:
            # A claim the oracle now names another live session for (the issue was handed over) carries that
            # session's check-by, not this one's (EL-T2512: homepage kept by #6515 after pr-drain claimed it).
            at = now if now is not None else time.time()
            mine = [w["marker"] for w in s["owned"] if w.get("marker")]
            # Check-bys exist only on CHECKBY_REPO issues (the oracle reads no other repo), so a claim elsewhere has
            # none to keep it: homepage's docs worktree `claude/6361-…` was read as apertis-ai/docs#6361, which does
            # not exist, and kept it as check-by-unknown for good.
            # Every session is also asked by its id (AnyFast, #10023: worktrees that name no issue), branch claims or
            # not: a comment-only claim beside a branch claim was never read (stima-api#12205, autoscale-7981).
            here = [(r, n) for r, n in s["claims"] if r == cfg["CHECKBY_REPO"]]
            cb = [checkby_state(r, n, cfg) for r, n in here
                  if claim_class(oracle_brief(r, n, cfg, at), r, n, s, at, mine, cfg)[0] != "ended"]
            # stima-api#12205 review I3: the search and its reads only for a session nothing else keeps
            held = held_gate(s, cfg, at, mine) if all(k.startswith(STATE_SOFT) for k in keep) else []
            if "OPEN" in cb or "check-by-open" in held:
                keep.append("check-by-open")
            elif "UNKNOWN" in cb or "check-by-unknown" in held:
                keep.append("check-by-unknown")
            keep.extend(k for k in held if not k.startswith("check-by-"))
    else:
        # the alarm's gates only decide an early close: a claimed session past IDLE_MINUTES keeps main's path
        waiting = (cfg.get("DONE_GRACE") == "apply" and said_waiting(s)
                   and not (s["claims"] and s["idle_min"] >= int(cfg["IDLE_MINUTES"])))
        if waiting:
            keep.extend(waiting_keeps(s, cfg, now if now is not None else time.time()))
        if not s["claims"] and not waiting:
            keep.append("claim-unknown")
        elif s["status"] == "idle" and s["idle_min"] >= idle_threshold(s, cfg):
            at = now if now is not None else time.time()
            marks, owed, unknown = [], [], []
            for r, n in s["claims"]:
                cls, overdue = claim_class(
                    oracle_brief(r, n, cfg, at), r, n, s, at, [w["marker"] for w in s["owned"] if w.get("marker")], cfg)
                marks.append(f"#{n}:{cls}" + (":stalled" if overdue else ""))
                if cls == "owed":
                    owed.append(f"#{n}")
                elif cls == "unknown":
                    unknown.append(f"#{n}")
            s["claim_marks"] = marks
            if owed:
                keep.append("owed-step:" + ",".join(owed))
            if unknown:
                keep.append("issue-unknown:" + ",".join(unknown))
            if cfg["CHECKBY_REPO"] and all(k.startswith(STATE_SOFT) for k in keep):
                # stima-api#12205: the path that closed autoscale-7981 read only its branch claim (#7981, another
                # session's step); its comment-only claim #12165 with a pending check-by was never asked about.
                keep.extend(held_gate(s, cfg, at, [w["marker"] for w in s["owned"] if w.get("marker")]))
        else:
            states = [issue_state(r, n) for r, n in s["claims"]]
            if any(st != "CLOSED" for st in states):
                keep.append("issue-open:" + ",".join(f"#{n}" for (_, n), st in zip(s["claims"], states)
                                                      if st != "CLOSED"))
    for w in s["owned"]:
        keep.extend(worktree_state(w, cfg))
    return keep


def _brief_kind(brief):
    k = BRIEF_KIND_RE.match(brief or "")
    return k.group(1) if k else ""


def can_close_now(s, cfg):
    """Idle past the session's own threshold: the only kind of session a run can close, so the only kind whose claims
    the oracle is asked about (stima-api#7904). A busy, shell or waiting session, or an idle one still under the
    threshold, is kept whatever the oracle says."""
    return s["status"] == "idle" and s["idle_min"] >= idle_threshold(s, cfg)


def judge_order(s, cfg):
    """Sort key: the sessions most likely to close come first, so a budget cut leaves only the busy ones unjudged
    (#6477: 13 of 18 ended `unjudged:run-budget`, so nothing was ever reaped). Idle past the threshold before the
    rest, protected last (they never close), fewer claims first (an issue each costs a lookup), longest idle first."""
    idle = can_close_now(s, cfg)
    names = [n for n in (s["tmux"], s.get("name")) if n]
    return (2 if protected(cfg, *names) else 0 if idle else 1, len(s["claims"]), -s["idle_min"])


def prefetch(sessions, cfg, now):
    """Fill the caches for every session at once, in judging order: all claimed issue states in one GraphQL call per
    repo, then the oracle briefs, comments and check-by reads, then the worktree checks, 8 at a time. Serially, at
    load 100, decide() spent 160 s in oracle_brief and the claim-time `gh issue view` calls alone outlasted
    RUN_BUDGET (#6477, EL-SESSION-CLOSE); each call is still bounded by its own subprocess timeout. A job not
    started by PREFETCH_BUDGET is dropped. Failures leave the cache empty: decide() retries."""
    batch_issue_states([ref for s in sessions for ref in s.get("claims") or ()])
    jobs = []
    for s in sorted(sessions, key=lambda x: judge_order(x, cfg)):  # candidates first: a budget cut drops the busy ones
        done = DONE_RE.search(s["last_text"]) or DONE_PHRASE_RE.search(s["last_text"])
        idle = can_close_now(s, cfg)
        # An oracle brief is read only for a session this run can close (stima-api#7904), or one whose waiting keyword
        # makes _decide() ask whether a claim is a person's step (person_step()): the label, not the verdict.
        brief = idle or bool(not s["asking"] and waiting_re(cfg).search(DONE_RE.sub("", s["last_text"])))
        for r, n in s.get("claims") or ():
            if brief:
                jobs.append(lambda r=r, n=n: oracle_brief(r, n, cfg, now))
            jobs.append(lambda r=r, n=n, sid=s["sid"]: claim_time(r, n, sid))
            if done and idle:
                jobs.append(lambda r=r, n=n: checkby_state(r, n, cfg))
        jobs.extend(lambda w=w: worktree_state(w, cfg) for w in s.get("owned") or ())
    budget = float(cfg.get("PREFETCH_BUDGET", "600"))

    def job(j):
        if time.monotonic() - RUN_START <= budget:
            try:
                j()
            except Exception:
                pass  # the cache stays empty and decide() asks again
    pool = ThreadPoolExecutor(max_workers=int(cfg.get("PREFETCH_WORKERS", "8")))
    try:
        for f in [pool.submit(job, j) for j in jobs]:
            f.result()  # a job never raises; the run deadline (SIGALRM) does, and it ends the sweep
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def claim_briefs(refs, cfg, now):
    return [(ref, oracle_brief(ref[0], ref[1], cfg, now)) for ref in refs]


# Per-session results of decide() that a re-decide on a changed brief must recompute, never carry over.
DECIDE_RESULTS = ("oracle_not_mine", "state_close", "state_shadow", "state_held", "state_error", "claim_marks",
                  "done_grace_shadow", "done_grace_error", "oracle_not_mine_shadow", "oracle_not_mine_error",
                  "false_waiting", "held_states", "held_cards", "done_release_shadow", "done_release_close",
                  "done_release_error", "done_release_held")


def confirm_close(s, cfg, keep):
    """`keep` after a fresh look at what a close rests on, for a session decide() would close (empty `keep`).

    The brief cache outlives a run (ORACLE_CACHE_MINUTES 45 > the 30-minute interval, stima-api#7904), so a close is the
    one verdict that may not rest on it: closing a session that still has a step is the costly direction, and the
    cache is keyed on the issue, not on what the issue said a moment ago. refresh_briefs() reads each claim's brief from
    the oracle now, and for a session with no claim the issues its text names (the alarm path's `named-claim:` gate).
    A key already read in this run (by session_state.judge()'s own confirmation, or a cache miss) is not read again.
    Nothing changed: `keep` stands. A brief changed, or came back unreadable: the session is decided again on the fresh
    briefs, the state record is dropped (it was judged on the old ones, so it releases nothing) and every earlier result
    is cleared. What that second decide does with an unreadable brief is what decide() always does: a claim path keeps
    the session (`issue-unknown:`), but a session ending in SESSION-DONE never read the claim's brief for anything but
    a check-by, so it closes as it did before this function. Only a session about to close pays the reads."""
    if keep:
        return keep
    # a route written since the pass began (a pass can take minutes) still keeps the session
    if cfg.get("DISPATCH_FILE") and (route := routed(dict(cfg, _routes=read_routes(cfg)), s["tmux"], time.time())):
        return [route]
    changed = refresh_briefs(s, cfg, time.time())
    if not changed:
        return keep
    for k in DECIDE_RESULTS:
        s.pop(k, None)
    s["state"] = None
    s["brief_changed"] = changed
    return decide(s, cfg)


def person_step(s, cfg, now=None):
    """True when the oracle's step for one of the session's worktree claims is a stop (a person's)."""
    at = now if now is not None else time.time()
    return any(_brief_kind(b) == "stop" for _, b in claim_briefs(s["claims"], cfg, at))


def named_issues(s, cfg, limit=8):
    """The issue numbers (`#N` in the session's name or last text, not already a claim) oracle_claims() looks at."""
    named = []
    for n in NAMED_RE.findall(f"{s.get('name', '')}\n{s['last_text']}"):
        if n not in named and (cfg["CHECKBY_REPO"], n) not in s["claims"]:
            named.append(n)
    return named[:limit]


def oracle_claims(s, cfg, now, limit=8):
    """Issues the session names (`#N` in its last text or name) whose oracle brief says THIS session is the
    claimant (its id or a worktree marker it owns); the claim a worktree-less session has no branch for."""
    repo = cfg["CHECKBY_REPO"]
    mine = [w["marker"] for w in s["owned"] if w.get("marker")]
    out = []
    for n in named_issues(s, cfg, limit):
        c = CLAIMANT_RE.search(oracle_brief(repo, n, cfg, now) or "")
        if c and (_same_session(c.group(1), s["sid"]) or any(_same_session(c.group(1), m) for m in mine)):
            out.append((repo, n))
    return out


ISO_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d")
PR_NAMED_RE = re.compile(r"\bPR\s*#\d+", re.I)
PR_DONE_RE = re.compile(r"\b(?:merged|closed|landed)\b|已\s*(?:合併|merge)", re.I)
PR_UNCERTAIN_RE = re.compile(r"\b(?:not|never|pending|awaiting|unmerged|unclosed|unlanded)\b|n['’]t\b|未|沒|没有", re.I)


def future_time(text, now):
    """The first ISO minute in `text` still ahead of `now`, or ""."""
    for iso in ISO_RE.findall(text):
        try:
            if calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M")) > now:
                return iso
        except ValueError:
            pass
    return ""


def foreign_prs(s, cfg):
    """`PR #N` the reply names whose head branch is an issue another live session claims: a handover note, not this
    session's work (#6477: sec-p1 named auth-audit's PR #6186 and stayed off would-close). Anything GitHub cannot
    answer, and any PR past NAMED_PR_LOOKUPS, stays this session's (kept)."""
    repo, out = cfg.get("CHECKBY_REPO") or "", set()
    for pr in PR_NAMED_RE.findall(s.get("last_text") or "")[:NAMED_PR_LOOKUPS]:
        n = pr.rsplit("#", 1)[1]
        key = ("head", repo, n)
        if key not in _pr_cache:
            rc, txt = run(["gh", "pr", "view", n, "-R", repo, "--json", "headRefName", "-q", ".headRefName"], 30) \
                if repo else (1, "")
            _pr_cache[key] = txt.strip() if rc == 0 else ""
        m = branch_issue(_pr_cache[key], repo, cfg["CHECKBY_REPO"]) if repo else None
        if m and m in s.get("other_claims", ()):
            out.add(n)
    return out


def live_work(text, now, foreign=()):
    """Why a reply that carries a close line still states live work (else ""): a `check-by` / `WAITING_UNTIL` time
    still ahead, an open `PR #N` (or `待 merge`), or a SESSION-DONE whose remainder starts `剩` / `remaining` and names
    an issue or PR. A SESSION-DONE that says nothing remains, with none of these, is not live work. `foreign` holds
    PR numbers that are not this session's; only the shadow verdict passes it, so a real close never depends on it."""
    for line in text.splitlines():
        if re.search(r"check-by|WAITING_UNTIL", line, re.I) and future_time(line, now):
            return "future-check-by:" + future_time(line, now)
        if re.search(r"待\s*merge", line, re.I):
            return "awaiting-merge"
        prs = PR_NAMED_RE.findall(line)
        # A completion word cannot prove multiple named PRs ended, or override a negation/pending state.
        # Keep ambiguous lines rather than assigning one PR's `merged` to its still-open neighbour (#6840).
        # The count stays on every PR named: a foreign PR's `merged` must not vouch for this session's own.
        if any(p.rsplit("#", 1)[1] not in foreign for p in prs) \
                and (len(prs) > 1 or PR_UNCERTAIN_RE.search(line) or not PR_DONE_RE.search(line)):
            return "open-pr-named"
    for m in DONE_RE.finditer(text):
        rest = m.group(1).strip()
        if re.match(r"剩|remain", rest, re.I) and re.search(r"#\d+", rest):
            return "done-line-remaining"
    return ""


def shadow_verdict(s, cfg, keep, now):
    """Report-only view of a KEPT session: {"would_close": why|"", "blocked": [issue numbers]}.

    would-close needs every keep reason to be a soft one (`claim-unknown`, a keyword `waiting`) and no work or
    person left: not protected or uiux/homepage, idle past the threshold, no uncommitted or unpushed work in a
    worktree or the cwd, no background child, no question or BLOCKED text, no oracle stop. Then either no claim
    (worktree or oracle) and a close line, or every claim `ended`. Nothing acts on it."""
    blocked = []

    def block(n):
        if n not in blocked:
            blocked.append(n)
    for n in BLOCKED_RE.findall(s["last_text"]):
        block(n)
    idle = s["status"] == "idle" and s["idle_min"] >= idle_threshold(s, cfg)
    claims = list(s["claims"])
    marks = []
    mine = [w["marker"] for w in s["owned"] if w.get("marker")]

    def judge(refs):
        for (r, n), b in zip(refs, [oracle_brief(r, n, cfg, now) for r, n in refs]):
            for m in BLOCKED_RE.findall(b or ""):
                block(m)
            marks.append(classify_claim(b, s["sid"], now, s.get("other_sids", ()), mine)[0])
    if idle:
        judge(claims)  # worktree claims: decide() already briefed them, so these hit the cache
    out = {"would_close": "", "blocked": blocked, "claims": claims}
    never = [n for n in (s["tmux"], s.get("name")) if n]
    if (not keep or not idle or blocked or s["asking"] or s["bg_shells"] or s.get("sub_active")
            or any(not k.startswith(SOFT_KEEP) for k in keep)
            or name_hit(never_patterns(cfg), never)
            or protected(cfg, *never)):
        return out
    cwd_wt = [] if any(str(w["path"]) == s.get("cwd") for w in s["owned"]) or not s.get("cwd") \
        else [{"path": Path(s["cwd"])}]
    if any(worktree_state(w, cfg) for w in [*s["owned"], *cwd_wt]):
        return out
    # Only a session every cheap gate leaves standing pays for the oracle lookups of the issues its text names.
    named = oracle_claims(s, cfg, now)
    claims += named
    judge(named)
    if blocked:
        return out
    text = s["last_text"]
    if not claims:
        at = now if now is not None else time.time()
        live = live_work(text, at)
        if live == "open-pr-named":  # the only reason that costs a GitHub read to answer
            live = live_work(text, at, foreign_prs(s, cfg))
        # A wake can be named in any words (#6477: cve-6725 said `喚醒`), so here any time ahead counts, unless a
        # SESSION-DONE owns it: that line names who wakes the session. Not in live_work(): decide() reads that.
        if live or (future_time(text, at) and not DONE_RE.search(text)):
            pass  # the text still states live work: a close line beside it is not "nothing left" (EL-LEO-T2570)
        elif DONE_RE.search(text) or DONE_PHRASE_RE.search(text) or CLOSE_LINE_RE.search(text):
            out["would_close"] = "no claim, close line"
        elif keep == ["claim-unknown"] and s["idle_min"] >= float(cfg.get("NOCLAIM_IDLE_MINUTES", "480")):
            # A session that finished without a close line never closes (founder 2026-10-29: 「session 如果已經都
            # 完全做完, 該session就應該自己關掉」). Shadow first (SCRIPT-SAFE): nothing else keeps it, nothing is
            # unpushed, no claim anywhere, and nobody typed to it for NOCLAIM_IDLE_MINUTES.
            out["would_close"] = f"no claim, idle {s['idle_min'] / 60:.0f}h, no close line"
    elif all(m == "ended" for m in marks):
        out["would_close"] = "all claims ended"
    return out


def summary(s):
    m = DONE_RE.search(s["last_text"])
    if not m and s.get("oracle_not_mine"):  # the close line the session did not write (#7001): who wakes each claim
        return ("SESSION-DONE (derived, oracle:not-mine): "
                + "; ".join(f"#{n} {_cell(w, 120)}" for n, w in s["oracle_not_mine"].items()))[:300]
    lines = s["last_text"].strip().splitlines()
    return (m.group(1) if m else lines[-1] if lines else "")[:200]


# ---------- reap and verify ----------

def notify(msg):
    run(["osascript", "-e", f"display notification {json.dumps(msg)} with title \"session-reaper\""])


def comment(issue_ref, body):
    repo, num = issue_ref
    return run(["gh", "issue", "comment", num, "-R", repo, "--body", body], 60)[0] == 0


def verify(s, snapshot):
    """Every check that must hold after a reap; returns the failures."""
    fails = []
    table = ps_table()
    if s["pid"] in table and table[s["pid"]][1] == s["start"]:
        fails.append(f"claude pid {s['pid']} still running")
    orphans = survivors(table, snapshot)
    if orphans:
        # Executable name only: arguments can carry credentials, and this text goes to an issue.
        fails.append("orphan processes: " + ", ".join(
            f"{p} {os.path.basename(table[p][2].split(' ', 1)[0])}" for p, _ in orphans))
    if pane_exists(s["pane"]):
        fails.append(f"tmux pane {s['pane']} still exists")
    if s.get("killed_session") and tmux("has-session", "-t", s["session_id"])[0] == 0:
        fails.append(f"tmux session {s['tmux']} ({s['session_id']}) still exists")
    if Path(s["file"]).exists():
        fails.append(f"session file {s['file']} still exists")
    for w in s["owned"]:
        if (w["gitdir"] / "locked").exists():
            fails.append(f"worktree {w['path']} is locked")
        if (w["gitdir"] / "index.lock").exists():
            fails.append(f"worktree {w['path']} has index.lock")
    return fails


def close_info(s, cfg, now):
    """Why and after how long a session is closed, for the closed-sessions entry (stima-api #7904): UTC time, idle
    minutes, the threshold that applied (IDLE_MINUTES, or DONE_GRACE_MINUTES), whether the transcript ends on a done
    line, and the rule that released it."""
    thr = idle_threshold(s, cfg)
    if s.get("done_release_close"):
        thr = min(thr, float(cfg.get("DONE_RELEASE_MINUTES") or DEFAULTS["DONE_RELEASE_MINUTES"]))
    reason = ("mem-recycle" if s.get("mem_recycle") else "state-done" if s.get("state_close")
              else "done-release" if s.get("done_release_close")
              else "not-mine" if s.get("oracle_not_mine")
              else "done-grace" if thr < float(cfg["IDLE_MINUTES"]) else "idle")
    return {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "idle_min": round(float(s.get("idle_min") or 0)),
            "threshold": round(thr), "said_done": bool(said_done(s)), "reason": reason}


def write_record(s, cfg, now, status):
    """The context a person or `--resume` needs once the session is gone, written before /exit."""
    d = Path(os.path.expanduser(cfg["REAPED_DIR"]))
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{s['tmux']}.json"
    claims, not_mine = close_claims(s, cfg)
    rec = {"tmux": s["tmux"], "name": s.get("name", ""), "sid": s["sid"], "cwd": s["cwd"],
           "claims": [f"{r}#{n}" for r, n in claims],
           "worktrees": [{"path": str(w["path"]), "branch": w.get("branch", "")} for w in s["owned"]],
           "last_text": s["last_text"][-2000:], "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
           "status": status, "pid": s.get("pid"), "start": s.get("start", ""),
           "pane": s.get("pane", ""), "session_id": s.get("session_id", ""),
           # #7001: the claims closed as not this session's step, and (#12205) the held cards; finish_close() releases
           # none of them
           "oracle_not_mine": not_mine,
           "close": close_info(s, cfg, now),
           "resume": f"tmux new-session -d -s {s['tmux']} -c {s['cwd']} 'claude --resume {s['sid']}'"}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n")
    tmp.replace(path)
    return path


def mark_record(path, outcome):
    try:
        rec = json.loads(path.read_text())
        rec["status"] = "reaped" if outcome == "reaped" else f"aborted:{outcome}"
        tmp = path.with_suffix(".tmp")  # whole or not at all, as write_record: a torn record would be unreadable
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n")
        tmp.replace(path)
    except (OSError, ValueError):
        pass


CLAIM_BY_SESSION_RE = re.compile(r"Claimed by[^\n]*?session\s+`?([0-9a-f]{8,}(?:-[0-9a-f-]+)?)`?", re.I)


def claims_session(body, sid):
    """True when a comment claims for this session: its full id or a prefix of it (the usual 8-hex claim)."""
    sid = sid.lower()
    for m in CLAIM_BY_SESSION_RE.finditer(body or ""):
        cid = m.group(1).lower()
        if sid.startswith(cid) or cid.startswith(sid):
            return True
    return False


RELEASED_BY_RE = re.compile(r"\A\s*Released by[^\n]*?session\s+`?([0-9a-f]{8,}(?:-[0-9a-f-]+)?)`?", re.I)


def claim_card_state(repo, num, sid, cfg, cached=False):
    """closed, released, open, unknown or none: the claimed issue read back before a close (stima-api#11279, Leo:
    「關前 REST 讀回卡 closed」). `released`: an open issue whose newest `Released by ... session <id>` first line for this
    session is newer than its newest claim for it. A pull request MERGED or CLOSED is closed. A number GitHub has no
    issue for in another repo is the CHECKBY_REPO card of that number (branch `claude/11279-x` in a cc-reaper
    worktree); missing there too, it is no card (`none`). Anything gh cannot say is unknown, which keeps the session.
    `cached`: from what this run already read only; a read it would need makes the card unknown (stima-api#12453)."""
    home = cfg.get("CHECKBY_REPO") or ""
    if cached and (repo, str(num)) not in _issue_cache:
        return "unknown"
    state = issue_state(repo, num)
    if (repo, str(num)) in _issue_missing and home and repo != home:
        if cached and (home, str(num)) not in _issue_cache:
            return "unknown"
        repo, state = home, issue_state(home, num)
    if (repo, str(num)) in _issue_missing:
        return "none"
    if state in ("CLOSED", "MERGED"):
        return "closed"
    if state != "OPEN":
        return "unknown"
    if cached and (repo, num) not in _comments_cache:
        return "unknown"
    comments = issue_comments(repo, num, cfg)
    if comments is None:
        return "unknown"
    bodies = [str(c.get("body") or "") for c in comments if isinstance(c, dict)]
    me = sid.lower()
    released = [i for i, b in enumerate(bodies) if (m := RELEASED_BY_RE.match(b))
                and (me.startswith(m.group(1).lower()) or m.group(1).lower().startswith(me))]
    claimed = [i for i, b in enumerate(bodies) if claims_session(b, sid)]
    return "released" if released and (not claimed or released[-1] > claimed[-1]) else "open"


def has_marker(issue_ref, sid):
    """True when the issue has our marker in a comment after the session's newest claim, False when it has none
    there; None when gh could not say. A resumed session keeps its id, so a claim it makes after an earlier release
    needs a release of its own at the next reap (stima-api#7000), or the claim hangs on a dead session."""
    repo, num = issue_ref
    rc, out = run(["gh", "issue", "view", num, "-R", repo, "--json", "comments"], 60)
    if rc != 0:
        return None
    try:
        bodies = [c.get("body") or "" for c in json.loads(out).get("comments", [])]  # oldest first
    except (ValueError, AttributeError):
        return None
    mark = f"session-reaper:{sid}"
    marked = [i for i, b in enumerate(bodies) if mark in b]
    claimed = [i for i, b in enumerate(bodies) if mark not in b and claims_session(b, sid)]
    return bool(marked) and (not claimed or marked[-1] > claimed[-1])


OBSERVING_BRIEF = re.compile(r"^delivery #\d+: observing(?: \([^)]*\))? -> (\S+(?: \S+)?)")


def observing_tail(brief):
    m = OBSERVING_BRIEF.match(brief or "")
    if not m:
        return ""
    pending = m.group(1).endswith(" check-by")
    return ("\n\nSTATUS blocked\nobserve-owner: none. The session that held this observing card is gone, so nobody owns "
            "the observation. " + ("Its check-by still stands. " if pending else "It has no check-by. ")
            + "The next session to take the card posts `observe-owner:` and a check-by, or closes it (stima-api#11474).")


DISPATCHER = "the stranded-step dispatcher (theQuert/skills `hooks/stranded-step-dispatcher.py`, every 1800 s)"
TPE_OFFSET = 8 * 3600  # Asia/Taipei has no daylight saving


def card_eta(ref, cfg, now):
    """`MM-DD HH:MM` (Asia/Taipei) the card's next step is due: the oracle's pending or due check-by when it is still
    ahead, else now + 30 minutes (the dispatcher's next run)."""
    d = oracle_json(ref[0], ref[1], cfg)
    due = None
    if isinstance(d, dict):
        due = _iso_epoch(d.get("pending_check_by") or d.get("due_check") or "")
    at = due if due is not None and due > now else now + 1800
    return time.strftime("%m-%d %H:%M", time.gmtime(at + TPE_OFFSET))


def handoff_line(ref, sid, cfg, now, kept):
    """`next owner: ...; ETA MM-DD HH:MM (Asia/Taipei)` for a card a close leaves open (stima-api#12205). The owner is
    the session the oracle names claimant when that is another session; else the dispatcher, which resumes this
    session id at the card's next step while the claim stands (`kept`), or takes the step for the released claim."""
    d = oracle_json(ref[0], ref[1], cfg) if ref[0] == cfg.get("CHECKBY_REPO") else None
    if not isinstance(d, dict):
        return "next owner: unknown (the oracle could not be read); ETA unknown"
    c = d.get("claimant")
    other = str(c.get("session") or "") if isinstance(c, dict) else ""
    if other and not _same_session(other.lower(), sid.lower()):
        owner = f"session `{other}`, the oracle's claimant"
    elif kept:
        owner = f"{DISPATCHER}, resuming session `{sid}` at the card's next step"
    else:
        owner = f"{DISPATCHER}, taking the card's next step now that this claim is released"
    return f"next owner: {owner}; ETA {card_eta(ref, cfg, now)} (Asia/Taipei)"


def release_comment(rec_tmux, sid, cwd, ref, cfg, now):
    """The reap comment on a claimed issue. Its first line releases the claim (stima-api#7000): delivery_state.claimant()
    ends a claim at a `Released by ... session <id>` first line (#6134), so the issue reads unclaimed, not owned by a
    dead session. `next:` is the oracle's first line, read before the release; the marker keeps the post once."""
    repo, num = ref
    brief = oracle_brief(repo, num, cfg, now)
    step = brief.splitlines()[0] if brief else f"unread; run `delivery_state.py {num} --brief`"
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    return (f"Released by {rec_tmux} session {sid} (reaped {at}); next: {step}\n\n"
            f"Session `{rec_tmux}` (`{sid}`) finished and was reaped by session-reaper. "
            f"Resume it with `cd {cwd} && claude --resume {sid}`.{observing_tail(brief)}"
            f"{handoff_tail(ref, sid, cfg, now, False)}\n\n<!-- session-reaper:{sid} -->")


def handoff_tail(ref, sid, cfg, now, kept):
    """"\\n\\n" + handoff_line() for a card the oracle does not read as closed, else "" (nothing is left to own)."""
    d = oracle_json(ref[0], ref[1], cfg)
    if isinstance(d, dict) and d.get("state") == "closed":
        return ""
    return "\n\n" + handoff_line(ref, sid, cfg, now, kept)


def notmine_comment(rec_tmux, sid, cwd, why, pid=None, handoff=""):
    """The close comment on a claim the oracle says is not the session's step (stima-api #7001). It is never a release:
    no `Released by` (or `Claimed by`) first line, so delivery_state.claimant() still names this session and the
    stranded-step dispatcher resumes it at its check-by or wake, with its context. The reason goes in inline code, so
    a check-by time it quotes schedules nothing. Its marker is not the `session-reaper:<sid>` one: that marker says the
    session was closed as finished, and a session resumed after this close still gets that comment (and with #7000
    its release) when it is closed as finished. The pid makes each close of a resumed session its own."""
    why = _cell(why, 200).replace("`", "'")
    return (f"Session `{rec_tmux}` (`{sid}`) was closed by session-reaper: the oracle says the step is not its own "
            f"(`{why}`). The claim stays with it, not released, so it is resumed with "
            f"`cd {cwd} && claude --resume {sid}` when that step comes back.{handoff}\n\n<!-- {notmine_mark(sid, pid)} -->")


def notmine_mark(sid, pid):
    return f"session-reaper-notmine:{sid}:{pid}"


def notmine_posted(ref, sid, pid):
    """True/False when the issue has (no) not-mine close comment for this close; None when gh could not say."""
    comments = issue_comments(*ref)
    if comments is None:
        return None
    return any(notmine_mark(sid, pid) in (c.get("body") or "") for c in comments if isinstance(c, dict))


def finish_close(rec_tmux, sid, cwd, claims, summ, pane, session_id, alone, cfg, now, pid=None, not_mine=None, close=None):
    """The steps after claude has exited, safe to repeat: each checks for its own earlier effect.
    Returns False when a step could not be confirmed (the record then stays "exiting").
    `not_mine` ({issue number: why}, #7001): those claims get notmine_comment(), never a release."""
    not_mine = {str(k): v for k, v in (not_mine or {}).items()}
    log = Path(os.path.expanduser(cfg["CLOSED_LOG"]))
    log.parent.mkdir(parents=True, exist_ok=True)
    # One entry per close, not per session id: a resumed session that is closed again needs its own entry (#6477:
    # apertis-ops's second close left none, because its id was already in the log). Its pid is new on every resume.
    mark, summ = f"<!-- pid:{pid} -->", " ".join(summ.split())  # one line, so the id and the mark share it
    # A second comment after the pid mark, so every reader of the line (the sid, the pid mark, the header) is unchanged.
    tail = (" <!-- close: at={at} idle={idle_min} threshold={threshold} said_done={sd} reason={reason} -->".format(
        sd=str(close["said_done"]).lower(), **close) if close else "")
    try:
        done = any(sid in ln and mark in ln for ln in log.read_text().splitlines())
    except OSError:
        done = False
    if not done:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        issues = " ".join(f"{r}#{n}" for r, n in claims) or "-"
        with log.open("a") as fh:
            fh.write(f"\n## {stamp} session-reaper (resume: claude --resume <sid>)\n"
                     f"- {rec_tmux} {sid} cwd={cwd} issues={issues} — {summ} {mark}{tail}\n")
    ok = True
    for ref in [r for r in claims if str(r[1]) in not_mine]:  # #7001: never a release, so the claim stays
        seen = notmine_posted(ref, sid, pid)
        if seen is False:
            ok = comment(ref, notmine_comment(rec_tmux, sid, cwd, not_mine[str(ref[1])], pid,
                                              handoff_tail(ref, sid, cfg, now, True))) and ok
        elif seen is None:
            ok = False
    claims = [r for r in claims if str(r[1]) not in not_mine]
    for ref in claims:
        seen = has_marker(ref, sid)
        if seen is False:
            ok = comment(ref, release_comment(rec_tmux, sid, cwd, ref, cfg, now)) and ok
        elif seen is None:
            ok = False
    return ok


# `claude …` from a shell, or the versioned binary itself (`~/.local/share/claude/versions/2.1.293 --resume`).
CLAUDE_CMD = re.compile(r"(^|/)claude$|/claude/versions/[^/]+$")
STALE_EXITING_SECONDS = 24 * 3600


def claude_under(table, root):
    """True when root or any process below it is a claude."""
    pids = [root] + [p for p, _ in descendants(table, root)]
    for p in pids:
        cmd = table.get(p, (0, "", ""))[2].split()
        if any(CLAUDE_CMD.search(w) for w in cmd[:2]):
            return True
    return False


def close_bare_pane(rec, pane, cfg):
    """Kill the pane (its tmux session when it is the only pane) an `exiting` record names, only when it is that
    record's own tmux session (name and id), no client is attached, its process is a bare shell with nothing below it,
    and it holds no never-kill pid. True when killed."""
    if not pane or not pane_exists(pane):
        return False
    st = pane_state(pane)
    if not st or st["session"] != rec.get("tmux") or st["session_id"] != rec.get("session_id"):
        return False
    rc, attached = tmux("display", "-p", "-t", pane, "#{session_attached}")
    if rc != 0 or attached.strip() != "0":
        return False
    table = ps_table()
    pp = st["pane_pid"]
    cmd = os.path.basename(table[pp][2].split(" ", 1)[0]) if pp in table else ""
    if cmd not in BARE_SHELLS or descendants(table, pp) or never_kill_hit(table, pp, rec.get("pid") or pp, cfg):
        return False
    rc = tmux("kill-session", "-t", st["session_id"])[0] if st["alone"] else tmux("kill-pane", "-t", pane)[0]
    return rc == 0


def recover_exiting(cfg, now):
    """A crash after /exit leaves reaped/<tmux>.json at "exiting": finish those whose claude is gone.
    Never comments on or kills a session that is alive; returns report lines for stale records."""
    notes = []
    d = Path(os.path.expanduser(cfg["REAPED_DIR"]))
    table = ps_table()
    if not table:
        return notes  # ps failed: nothing can be proven dead, leave every record for the next run
    for path in sorted(d.glob("*.json")):
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        pid = rec.get("pid")
        if rec.get("status") != "exiting" or not pid:
            continue
        if pid in table and table[pid][1] == rec.get("start"):
            continue  # still running: a live reap or an earlier abort, not ours to finish
        pane = rec.get("pane")
        if pane and pane_exists(pane):
            st = pane_state(pane)
            if not st:
                continue  # cannot see the pane: not proof of anything
            if claude_under(table, st["pane_pid"]):
                mark_record(path, "alive")  # the user kept or restarted claude here: not ours
                continue
        claims = [tuple(c.rsplit("#", 1)) for c in rec.get("claims", []) if "#" in c]
        if not finish_close(rec["tmux"], rec["sid"], rec["cwd"], claims, (rec.get("last_text") or "").strip()[:120],
                            pane, rec.get("session_id"), True, cfg, now, pid, rec.get("oracle_not_mine"), close=rec.get("close")):
            # stima-api#11279: the close was decided and claude has exited; only its comment is unconfirmed (a claim on
            # a number its repo has no issue for never confirms: machb-10692's shell stood 97 h). The record stays
            # `exiting`, so the comment is retried every run, but the bare shell it left is closed now.
            if close_bare_pane(rec, pane, cfg):
                notes.append(f"{rec['tmux']} ({rec['sid']}): claude had exited; its bare shell closed, issue comment "
                             "still unconfirmed")
            try:
                if now - path.stat().st_mtime > STALE_EXITING_SECONDS:
                    notes.append(f"{rec['tmux']} ({rec['sid']}): record exiting over 24h, issue comment unconfirmed")
            except OSError:
                pass
            continue
        if pane and pane_exists(pane):
            st = pane_state(pane)
            if st and never_kill_hit(table, st["pane_pid"], pid, cfg):
                mark_record(path, "never-kill")  # finished, but its pane holds a never-kill pid: left open
                continue
            if st and st["session"] == rec["tmux"] and st["session_id"] == rec.get("session_id"):
                if st["alone"]:
                    tmux("kill-session", "-t", st["session_id"])
                else:
                    tmux("kill-pane", "-t", pane)
        mark_record(path, "reaped")
    return notes


def reap(s, cfg, now, recycle=False):
    """Return (outcome, failures). outcome is reaped, or skipped:<why>. `recycle` (stima-api#14336): the session is
    started again right after, so the close writes no closed-sessions entry and comments on no claim, and a claim stays."""
    if recycle:
        s["mem_recycle"] = True
    if s.get("kind") == "bg":
        return "skipped:kind:bg", []
    # Everything gather saw may be minutes old: re-check that nobody has touched the session.
    try:
        fresh = json.loads(Path(s["file"]).read_text())
    except (OSError, ValueError):
        return "skipped:session-file-unreadable", []
    if fresh.get("kind") == "bg":
        return "skipped:kind:bg", []
    if fresh.get("status") != "idle" or fresh.get("statusUpdatedAt") != s["status_at"]:
        return "skipped:session-changed", []
    table = ps_table()
    if s["pid"] not in table or table[s["pid"]][1] != s["start"] or not foreground(s["pid"]):
        return "skipped:not-foreground", []
    state = pane_state(s["pane"])
    if not state or not is_ancestor(table, state["pane_pid"], s["pid"]):
        return "skipped:pane-changed", []
    if protected(cfg, state["session"], s["name"]):
        return "skipped:protected", []
    if never_kill_hit(table, state["pane_pid"], s["pid"], cfg):
        return "skipped:never-kill", []
    if not empty_prompt(state):
        return "skipped:prompt-not-empty", []
    s["tmux"], s["session_id"] = state["session"], state["session_id"]
    alone = state["alone"]
    snapshot = descendants(table, s["pid"])
    s["record"] = write_record(s, cfg, now, "exiting")
    try:  # until claude is confirmed gone, a crash must not leave "exiting" for recovery to act on
        tmux("send-keys", "-t", s["pane"], "-l", "/exit")
        time.sleep(0.5)
        typed = pane_state(s["pane"])
        if not typed or cursor_line(typed) != "❯ /exit":
            # The input was not empty after all (cursor moved into a draft): take our text back out.
            tmux("send-keys", "-t", s["pane"], *["BSpace"] * len("/exit"))
            return "skipped:input-not-empty", []
        tmux("send-keys", "-t", s["pane"], "Enter")
        deadline = time.time() + EXIT_WAIT_SECONDS
        ps_unknown = False
        while time.time() < deadline:
            time.sleep(1)
            try:
                gone = s["pid"] not in ps_table()
                ps_unknown = False
            except subprocess.TimeoutExpired:  # state unknown: still check the menu below (cc-reaper#173)
                gone, ps_unknown = False, True
            if gone:
                break
            state = pane_state(s["pane"])
            if state and MENU_TEXT in state["screen"]:
                tmux("send-keys", "-t", s["pane"], "Escape")  # Esc is Stay: background tasks keep running
                time.sleep(1.5)
                state = pane_state(s["pane"])
                if state and MENU_TEXT in state["screen"]:
                    return "skipped:menu-stuck", [f"exit menu still open in {s['tmux']} after Esc"]
                return "skipped:background-tasks", []
        else:
            if ps_unknown:  # /exit sent, ps never answered: claude may still run, so main marks the record aborted (fail closed, never handed to recover_exiting)
                return "skipped:exit-unconfirmed", [f"{s['tmux']}: ps timed out in the exit wait; nothing closed"]
            return "skipped:exit-timeout", [f"claude pid {s['pid']} did not exit within {EXIT_WAIT_SECONDS}s"]
    except Exception:
        mark_record(s["record"], "exception")
        raise
    claims, not_mine = close_claims(s, cfg)
    if not recycle and not finish_close(s["tmux"], s["sid"], s["cwd"], claims, summary(s), s["pane"],
                                        s["session_id"], alone, cfg, now, s["pid"], not_mine, close=close_info(s, cfg, now)):
        return "skipped:close-unconfirmed", [f"{s['tmux']}: log or issue comment not confirmed; record stays exiting"]
    # Kill only what this session owned: the whole tmux session if it was its only pane.
    # Recount just before the kill: a window opened during the exit wait must survive. A pane
    # that closed with claude leaves nothing of this session's to kill.
    still_alone = False
    if pane_exists(s["pane"]):
        state = pane_state(s["pane"])
        if state and never_kill_hit(ps_table(), state["pane_pid"], s["pid"], cfg):
            return "skipped:never-kill", [f"{s['tmux']}: claude exited, pane {s['pane']} left open: it holds a never-kill pid"]
        still_alone = alone and bool(state and state["alone"])
        tmux("kill-session", "-t", s["session_id"]) if still_alone else tmux("kill-pane", "-t", s["pane"])
    s["killed_session"] = still_alone
    time.sleep(1)
    return "reaped", verify(s, snapshot)


def alert(cfg, lines, title="session-reaper verification failed:"):
    msg = "; ".join(lines)
    notify(msg[:200])
    m = re.fullmatch(r"([^#\s]+)#(\d+)", cfg["TRACKING_ISSUE"])
    if m and not comment((m.group(1), m.group(2)), title + "\n\n" + "\n".join(f"- {l}" for l in lines)):
        notify("session-reaper could not post the failure to " + cfg["TRACKING_ISSUE"])


# ---------- dead claims (stima-api#7527) ----------
# A claim whose claimant's name matches nothing alive is released with the comment the oracle already honours, so the
# issue reads unclaimed and the stranded-step dispatcher can take its step. The test is the name (and the session id),
# never the harness: a codex session, a custom name and a Claude session are judged alike.
DEAD_CLAIM_PAGE = 50  # search results per page, as the rest of the reaper's GitHub reads
DEAD_CLAIM_PAGES = 20  # search's own ceiling is 1000 results
DEAD_CLAIM_BATCH = 25  # issues per GraphQL request: their comment bodies are the payload, not the aliases
DEAD_CLAIM_FALLBACKS = 10  # `gh issue view` reads a run may spend on an issue with more than 100 comments
DEAD_CLAIM_MARK = "session-reaper-dead-claim:"
_oracle_module = []


def load_oracle(cfg):
    """stima-api's delivery_state module from ORACLE_ROOT (its claimant() is the one grammar for who holds an issue),
    or None when it cannot be imported."""
    if _oracle_module:
        return _oracle_module[0]
    root = Path(os.path.expanduser(cfg["ORACLE_ROOT"])) / "scripts" / "ci"
    if not (root / "delivery_state.py").is_file():
        return None
    sys.path.insert(0, str(root))
    try:
        import delivery_state  # noqa: PLC0415
    except Exception:  # noqa: BLE001 (a checkout that cannot import is the same as none)
        return None
    finally:
        sys.path.remove(str(root))
    _oracle_module.append(delivery_state)
    return delivery_state


def read_tmux_names():
    """Lowercased names of the tmux sessions that exist; None when tmux cannot say (not running, not installed, timed
    out), which is not the same as an empty list."""
    rc, out = tmux("list-sessions", "-F", "#{session_name}")
    if rc != 0:
        return None
    return {line.strip().lower() for line in out.splitlines() if line.strip()}


# ---------- no-agent claimants (stima-api#12322) ----------
# A tmux session paused with `exec sleep` (or whose pane died) kept its name, so read_tmux_names() counted it a live
# claimant for good and its cards never went back to the pool. Liveness is the pane's process tree, never the name.
NO_AGENT_PANES = "#{session_name}\t#{session_id}\t#{pane_pid}\t#{pane_dead}\t#{session_activity}"
BARE_SHELL_FLAGS = {"-l", "-i", "--login"}  # a shell with only these runs nothing of its own


def _pane_empty(table, pid, dead):
    """True only for a pane certain to hold no agent: dead, or a live pane whose whole process tree is bare shells and
    `sleep` (`exec sleep`, a shell over `sleep`, an idle shell). Anything else (claude, codex, ssh, docker exec, mosh,
    an editor, a pid ps does not list) may be an agent, here or on another host, and is never no-agent."""
    if dead == "1":
        return True
    if pid not in table:
        return False
    bare = set()  # pids of shells that run nothing of their own (no script, no -c)
    for p in [pid] + [p for p, _ in descendants(table, pid)]:
        words = table.get(p, (0, "", ""))[2].split()
        cmd = os.path.basename(words[0]) if words else ""
        if cmd == "login" or (cmd in BARE_SHELLS and all(w in BARE_SHELL_FLAGS for w in words[1:])):
            bare.add(p)
        elif cmd == "sleep" and (p == pid or table[p][0] in bare):
            continue  # `exec sleep` at the pane root, or a bare shell's own sleep: a pause, not a waiter
        else:
            return False  # a script, `sh -c ...`, a sleep under one of them, or any other program
    return True


def pane_agents(panes, table):
    """{lowercased tmux name: {"id": session id, "agent": bool, "activity": epoch}} from `list-panes -a -F
    NO_AGENT_PANES` rows and one ps table. `agent` False means no-agent: every pane is certainly empty
    (_pane_empty()); True means an agent runs, or may run, there. `activity` is tmux's session_activity (input)."""
    out = {}
    for line in panes.splitlines():
        f = line.split("\t")
        if len(f) != 5 or not f[0].strip():
            continue
        e = out.setdefault(f[0].strip().lower(), {"id": f[1], "agent": False, "activity": 0.0})
        try:
            e["activity"] = max(e["activity"], float(f[4] or 0))
            empty = _pane_empty(table, int(f[2]), f[3].strip())
        except ValueError:
            empty = False  # a pane it cannot read is not evidence of no agent
        if not empty:
            e["agent"] = True
    return out


def read_pane_agents():
    """pane_agents() of the host now; None when tmux or ps cannot say (nothing is no-agent on a guess)."""
    rc, out = tmux("list-panes", "-a", "-F", NO_AGENT_PANES)
    if rc != 0:
        return None
    try:
        table = ps_table()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return pane_agents(out, table) if table else None


def no_agent_state_path(cfg):
    return Path(os.path.expanduser(cfg.get("NO_AGENT_STATE") or str(state_dir(cfg) / "no-agent-sessions.tsv")))


def read_no_agent_state(path):
    """{name: (tmux id, first sighting epoch)}, one row per session; a missing or broken file is empty."""
    rows = {}
    try:
        for line in Path(path).read_text().splitlines():
            f = line.split("\t")
            if len(f) == 3 and not line.startswith("#"):
                try:
                    rows[f[0]] = (f[1], float(f[2]))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def write_no_agent_state(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("# name\ttmux_id\tfirst_seen_epoch (session-reaper, stima-api#12322)\n"
                   + "".join(f"{n}\t{i}\t{t:.0f}\n" for n, (i, t) in sorted(rows.items())))
    os.replace(tmp, path)


def no_agent_sessions(cfg, now, liveness=None, record=True):
    """{"due": {name: first seen}, "young": {...}, "tmux": names} of the no-agent tmux sessions: `due` past
    NO_AGENT_GRACE_HOURS from their first sighting. The sighting rows are rewritten (atomically) with every no-agent
    session: one that has an agent again, or is gone, loses its row; one whose tmux id changed starts again. None when
    the panes cannot be read."""
    liveness = read_pane_agents() if liveness is None else liveness
    if liveness is None:
        return None
    path = no_agent_state_path(cfg)
    old = read_no_agent_state(path)
    rows = {}
    for name, e in liveness.items():
        if e["agent"]:
            continue
        was = old.get(name)
        first = was[1] if was and was[0] == e["id"] else now
        # rounds are 30 min apart: input since the last one (an agent back for a while) restarts the sighting
        rows[name] = (e["id"], min(now, max(first, float(e.get("activity") or 0))))
    if record and rows != old:
        write_no_agent_state(path, rows)
    grace = float(cfg.get("NO_AGENT_GRACE_HOURS") or DEFAULTS["NO_AGENT_GRACE_HOURS"]) * 3600
    never = (cfg.get("NO_AGENT_NEVER", DEFAULTS["NO_AGENT_NEVER"]) or "").split()
    due, young = {}, {}
    for name, (_, first) in rows.items():
        # stima-api#12453: a name the floor, NEVER_CLOSE or PROTECT holds is never closed, so its cards are never due
        if any(fnmatch.fnmatch(name, p.lower()) for p in never) or protected(cfg, name) \
                or name_hit(never_patterns(cfg), [name]):
            continue
        (due if now - first >= grace else young)[name] = first
    return {"due": due, "young": young, "tmux": set(liveness), "ids": {n: i for n, (i, _) in rows.items()}}


def pause_resume(cfg, name, sid):
    """The `resume` cell of the newest pause-file row naming this tmux session (or this session id), or ""."""
    found = ""
    for f in sorted(glob.glob(os.path.expanduser(cfg.get("NO_AGENT_PAUSE_FILES") or ""))):
        try:
            lines = Path(f).read_text().splitlines()
        except OSError:
            continue
        head = lines[0].split("\t") if lines else []
        if "session" not in head or "resume" not in head:
            continue
        for line in lines[1:]:
            row = dict(zip(head, line.split("\t")))
            if (row.get("session", "").strip().lower() == name
                    or (row.get("session_id") and _same_id(row["session_id"], sid))) and row.get("resume", "").strip():
                found = row["resume"].strip()
    return found


def no_agent_branches(cfg, sid):
    """Branches of the worktrees this session made (marker names its id) that hold unpushed work; they stay put."""
    out = []
    for w in worktrees(cfg):
        if w.get("marker") and str(sid)[:8].lower() in w["marker"].lower() and w.get("branch"):
            if any(p.startswith("unpushed:") for p in worktree_state(w, cfg)):
                out.append(f"{w['branch']} ({w['path']})")
    return out


def no_agent_handoff(comments, sid, name, claim_id):
    """`at: first line` of the newest comment after the claim that names the session (its id or tmux name), or ""."""
    at = next((i for i, c in enumerate(comments) if c.get("id") == claim_id), None)
    if at is None:
        return ""
    for c in reversed(comments[at + 1:]):
        body = str(c.get("body") or "")
        if DEAD_CLAIM_MARK in body:
            continue
        if str(sid)[:8].lower() in body.lower() or re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", body, re.I):
            bare = re.sub(r"(?s)<!--.*?(?:-->|\Z)", "", _outside_code(body))  # an unclosed <!-- too, as the oracle reads it
            lines = [x.strip() for x in bare.splitlines() if x.strip()]
            text = _cell(" / ".join(lines[:3]), 300).replace("`", "'").replace("<", "‹").replace(">", "›")
            if text and DEAD_CLAIM_MARK not in text:  # inline code with no angle bracket: nothing quoted can act
                return f"{c.get('createdAt')}: `{text}`"
    return ""


def no_agent_comment(who, label, claim_id, first_seen, handoff, resume, branches, brief=None, tmux_name=None):
    """`label` is the claimant's own label (the dedupe key the pass looks for); `tmux_name` the no-agent session."""
    sid, name = who["session"], (who.get("name") or "").strip()
    marker_label, label = label, tmux_name or label
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(first_seen))
    return (f"Released by {who.get('harness') or 'claude'} session {sid}" + (f" ({name})" if name else "")
            + f": tmux session `{label}` has had no `claude` process in its panes since {at}\n\n"
            f"session-reaper found the tmux session `{label}` alive with no agent running in it (paused or exited) for "
            "the no-agent grace, so this claim is released and the card goes back to the dispatch pool. The issue, its "
            "labels and its check-by are untouched; nothing was typed into the pane and no worktree or branch was removed."
            + "\n\n" + (f"Last handoff from the session on this card: {handoff}" if handoff
                        else "The session left no handoff comment on this card after its claim.")
            + (f"\n\nResume it with `{resume}` (pause record)." if resume else "")
            + ("\n\nUnpushed work stays in its worktree: " + ", ".join(f"`{b}`" for b in branches) + "."
               if branches else "")
            + observing_tail(brief) + f"\n\n<!-- {DEAD_CLAIM_MARK}{dead_claim_key(marker_label, claim_id)} -->")


def read_state_live(cfg, now):
    """(names, session ids) of the live entries of sessions.json (session_state.py, which the sweep rewrites every run);
    None when the file is missing, broken, of another version or older than session_state.MAX_AGE_SECONDS."""
    ss, _ = load_session_state()
    if not ss:
        return None
    doc = ss.read(ss.default_path(state_dir(cfg)), now)
    if doc is None:
        return None
    names, sids = set(), set()
    for x in doc["sessions"]:
        if not isinstance(x, dict):
            continue
        names |= {str(x[k]).strip().lower() for k in ("name", "tmux") if x.get(k)}
        if x.get("sid"):
            sids.add(str(x["sid"]).lower())
    return names, sids


CLAIMED_META = {}  # issue number -> {"title", "labels"} of the last search_claimed() (stima-api#12322: Helmway cards)


def search_claimed(repo):
    """[(number, updated_at)] of the open issues that have a `Claimed by` comment, newest update first: the oracle's own
    claim_candidates() query (delivery_state.py), paged by 50. None when the list is partial or cannot be read."""
    query = f'repo:{repo} is:issue is:open "Claimed by" in:comments'
    CLAIMED_META.clear()
    jq = ('{total: .total_count, incomplete: .incomplete_results, raw: (.items | length), '
          'items: [.items[] | select(.pull_request == null) | {n: .number, u: .updated_at, t: .title, '
          'l: [.labels[]?.name]}]}')
    found, seen = [], 0
    for page in range(1, DEAD_CLAIM_PAGES + 1):
        if budget_left() <= 0:  # stima-api#11279: a page started past the run budget is a run past its deadline
            return None
        rc, out = run(["gh", "api", "-X", "GET", "search/issues", "-f", "q=" + query, "-f", "sort=updated",
                       "-f", "order=desc", "-f", f"per_page={DEAD_CLAIM_PAGE}", "-f", f"page={page}", "--jq", jq],
                      min(90, max(5, budget_left())))
        try:
            if rc != 0:
                return None
            got = json.loads(out)
            if got["incomplete"] or int(got["total"]) > DEAD_CLAIM_PAGE * DEAD_CLAIM_PAGES:
                return None
            found += [(int(i["n"]), str(i["u"])) for i in got["items"]]
            CLAIMED_META.update({int(i["n"]): {"title": str(i.get("t") or ""), "labels": [str(x) for x in i.get("l") or ()]}
                                 for i in got["items"]})
            seen += int(got["raw"])
        except (ValueError, TypeError, KeyError):
            return None
        if got["raw"] < DEAD_CLAIM_PAGE or seen >= int(got["total"]):
            return found
    return None


def _comment_row(c):
    return {"id": str(c.get("id") or ""), "createdAt": str(c.get("createdAt") or ""), "body": str(c.get("body") or "")}


def read_comment_batches(repo, nums):
    """{number: comments} for the issues it could read in full, oldest first, 25 per GraphQL request; an issue whose
    last 100 comments are not all of them is read with `gh issue view` (a few a run), and one it cannot read is left
    out. A failed request leaves its issues out too: they are read again next run."""
    owner, name = repo.split("/")
    got = {}
    fallbacks = 0
    for i in range(0, len(nums), DEAD_CLAIM_BATCH):
        if budget_left() <= 0:  # the issues left out are read again next run
            break
        chunk = nums[i:i + DEAD_CLAIM_BATCH]
        fields = " ".join(f"i{n}: issue(number: {n}) {{ comments(last: 100) {{ pageInfo {{ hasPreviousPage }} "
                          f"nodes {{ id createdAt body }} }} }}" for n in chunk)
        query = f"query($o: String!, $n: String!) {{ repository(owner: $o, name: $n) {{ {fields} }} }}"
        rc, out = run(["gh", "api", "graphql", "-f", "o=" + owner, "-f", "n=" + name, "-f", "query=" + query],
                      min(120, max(5, budget_left())))
        try:
            data = json.loads(out)["data"]["repository"]
            if not isinstance(data, dict):
                raise ValueError("shape")
        except (ValueError, TypeError, KeyError):
            continue
        for n in chunk:
            conn = ((data.get(f"i{n}") or {}).get("comments")) or {}
            try:
                rows = [_comment_row(c) for c in conn["nodes"]]
                partial = bool(conn["pageInfo"]["hasPreviousPage"])
            except (KeyError, TypeError):
                continue
            if partial:
                if fallbacks >= DEAD_CLAIM_FALLBACKS or budget_left() <= 0:
                    continue
                fallbacks += 1
                full = fresh_comments(repo, n)
                if full is None:
                    continue
                rows = full
            got[n] = rows
    return got


def fresh_comments(repo, num):
    """The issue's comments now, never the run's memo; None when gh could not say."""
    _comments_cache.pop((repo, num), None)
    if budget_left() <= 0:
        return None
    rc, out = run(["gh", "issue", "view", str(num), "-R", repo, "--json", "comments", "-q", ".comments"],
                  min(60, max(5, budget_left())))
    try:
        rows = json.loads(out)
        return [_comment_row(c) for c in rows] if rc == 0 and isinstance(rows, list) else None
    except (ValueError, TypeError, AttributeError):
        return None


def _gh_epoch(stamp):
    try:
        return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def _same_id(a, b):
    a, b = str(a).lower(), str(b).lower()
    return len(a) >= 8 and len(b) >= 8 and (a.startswith(b) or b.startswith(a))


def dead_claim_key(label, claim_id):
    return f"{label}:{claim_id}"


def claim_facts(ds, comments, updated):
    """What the pass keeps of an issue between runs: who the oracle says holds it, the id and time of that claim's
    newest comment, the last time that session is heard from (its claim, or a later comment that names its id) and the
    dedupe keys already released. `claimant` None: the issue reads unclaimed."""
    facts = {"updated": updated, "claimant": None}
    who = ds.claimant(comments)
    if not who:
        return facts
    sid = str(who["session"]).lower()
    at = claim = None
    for i, c in enumerate(comments):
        lines = [x for x in str(c["body"]).splitlines() if x.strip()]
        if lines and CLAIM_LINE_RE.match(lines[0]) and claims_session(c["body"], sid):
            at, claim = i, c
    if claim is None:
        return facts | {"claimant": who, "claim_id": "", "claim_at": None, "last_at": None, "marked": []}
    claim_at = _gh_epoch(claim["createdAt"])
    last = claim_at
    aliases = set()
    for c in comments[at + 1:]:
        lines = [x for x in str(c["body"]).splitlines() if x.strip()]
        if lines and lines[0].strip().upper().startswith("STATUS "):
            aliases |= {m.group(1).lower() for x in lines[1:] if (m := STATUS_SESSION_RE.match(x))}
    for c in comments[at + 1:]:
        t = _gh_epoch(c["createdAt"])
        if t is not None and sid[:8] in c["body"].lower() and (last is None or t > last):
            last = t
    marked = sorted({m.group(1) for c in comments for m in re.finditer(re.escape(DEAD_CLAIM_MARK) + r"(\S+?) -->", c["body"])})
    return facts | {"claimant": who, "claim_id": claim["id"], "claim_at": claim_at, "last_at": last, "marked": marked,
                    "aliases": sorted(aliases)}


def dead_claim_comment(who, label, claim_id, since, brief=None):
    sid, name = who["session"], (who.get("name") or "").strip()
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    return (f"Released by {who.get('harness') or 'claude'} session {sid}" + (f" ({name})" if name else "")
            + f": session {label} is not in the live session list since {at}\n\n"
            f"session-reaper found no tmux session or sessions.json entry named `{label}` or carrying id `{sid}`, and "
            "nothing from that session on this issue for 6 hours or more, so its claim is released and the issue reads "
            "unclaimed. The issue, its labels and its check-by are untouched." + observing_tail(brief) + "\n\n"
            f"<!-- {DEAD_CLAIM_MARK}{dead_claim_key(label, claim_id)} -->")


def _load_json(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def release_dead_claims(cfg, now, apply, extra=((), ()), noagent=None):
    """Release, with one comment each, the claims of open issues whose claimant matches nothing alive. Returns
    {released, would, young, alive, deferred, unreadable, notes}. `apply` False (or DEAD_CLAIMS=shadow) lists what it
    would release and writes nothing to GitHub; DEAD_CLAIMS=off does nothing. A live list it cannot read (tmux,
    sessions.json), the oracle module or the issue list releases nothing and costs one note. `noagent`
    (no_agent_sessions(), stima-api#12322): a tmux session in its `due` set no longer counts as alive by its name under
    NO_AGENT_RELEASE=apply; under `shadow` its cards are listed on one note line and nothing changes."""
    mode = cfg.get("DEAD_CLAIMS", "apply")
    out = {"released": [], "would": [], "young": [], "alive": 0, "deferred": [], "unreadable": "", "notes": []}
    if mode == "off":
        return out

    def closed(why):
        out["unreadable"] = why
        out["notes"].append(f"dead claims: {why}; released nothing this round")
        return out
    names = read_tmux_names()
    if names is None:
        return closed("tmux not readable")
    state = read_state_live(cfg, now)
    if state is None:
        return closed("sessions.json not readable or stale")
    if any(why == "gather-budget" for _, why, live in SKIPPED if live):  # a live session this run never gathered
        return closed("a live session was not gathered in time")
    ds = load_oracle(cfg)
    if ds is None:
        return closed("oracle (delivery_state.py) not importable")
    repo = cfg["CHECKBY_REPO"]
    found = search_claimed(repo)
    if found is None:
        return closed("issue list not readable")
    live_names = state[0] | {str(x).strip().lower() for x in extra[0] if x}
    na_mode = cfg.get("NO_AGENT_RELEASE", DEFAULTS["NO_AGENT_RELEASE"]) if noagent else "off"
    # a name a live claude session carries (sessions.json, this run's gather) is live, whatever its tmux pane runs
    na_due = set(noagent["due"]) - live_names if na_mode != "off" else set()
    names = (names - na_due) | live_names
    sids = state[1] | {str(x).lower() for x in extra[1] if x}
    cache_path = Path(os.path.expanduser(cfg["DEAD_CLAIMS_CACHE"]))
    cache = _load_json(cache_path)
    need = [n for n, u in found if (cache.get(str(n)) or {}).get("updated") != u]
    got = read_comment_batches(repo, need) if need else {}
    cache = {str(n): cache[str(n)] for n, _ in found if str(n) in cache}
    for n, u in found:
        if n in got:
            cache[str(n)] = claim_facts(ds, got[n], u)
    updated_of = dict(found)
    unread = [n for n in updated_of if (cache.get(str(n)) or {}).get("updated") != updated_of[n]]
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache))
    except OSError:
        out["notes"].append("dead claims: cache not written")
    if unread:
        out["notes"].append(f"dead claims: {len(unread)} issue(s) not read this round: "
                            + ", ".join(f"#{n}" for n in unread[:10]))
    hours = float(cfg.get("DEAD_CLAIMS_HOURS", "6"))
    cap = int(cfg.get("DEAD_CLAIMS_MAX", "40"))
    due, na_held = [], {}
    for n, _ in found:
        e = cache.get(str(n))
        who = (e or {}).get("claimant")
        if not who or e.get("updated") != updated_of[n]:
            continue
        label = (who.get("name") or "").strip() or str(who["session"])
        na = (label.lower() if who.get("name") and label.lower() in na_due
              else next((a for a in e.get("aliases", []) if a in na_due), None))
        if na:
            na_held.setdefault(na, []).append(n)
        if ((label.lower() in names and who.get("name")) or any(a in names for a in e.get("aliases", []))
                or any(_same_id(who["session"], s) for s in sids)):
            out["alive"] += 1
        elif not e.get("claim_id") or e.get("last_at") is None:
            out["notes"].append(f"dead claims: #{n} claimant {label}: claim comment not placed, left alone")
        elif now - e["last_at"] < hours * 3600:
            out["young"].append((n, label, e["last_at"]))
        elif dead_claim_key(label, e["claim_id"]) in e.get("marked", []):
            continue
        else:
            due.append((n, label, e["last_at"], who, e["claim_id"], na))
    na_would, recheck = {}, []
    for d in [d for d in due if d[5]]:
        meta = CLAIMED_META.get(d[0])
        if meta is None:  # the search did not describe it: it could be a Helmway card, so it is kept
            out["notes"].append(f"no-agent release: #{d[0]} kept, its title and labels not read ({d[5]})")
            due.remove(d)
        elif "helmway" in " ".join([meta.get("title") or ""] + list(meta.get("labels") or ())).lower():
            out["notes"].append(f"no-agent release: #{d[0]} kept, a Helmway card ({d[5]})")
            due.remove(d)
        elif na_mode != "apply":  # shadow: listed before any check-by read, never released
            na_would.setdefault(d[5], []).append(d[0])
            due.remove(d)
    held = [d for d in due if checkby_state(repo, d[0], cfg) != "CLEAR"]
    for n, label, *_ in held:
        out["notes"].append(f"dead claims: #{n} claimant {label}: check-by open or unread, claim kept for its wake")
    due = [d for d in due if d not in held]
    for n, label, since, who, claim_id, na in due:
        if na and mode == "apply" and apply and len(out["released"]) < cap:
            if not recheck:  # minutes may have passed since the panes were read: read them again before any post
                recheck.append(read_pane_agents())
            now_e = (recheck[0] or {}).get(na)
            if not now_e or now_e["agent"] or now_e["id"] != (noagent.get("ids") or {}).get(na, now_e["id"]):
                out["notes"].append(f"no-agent release: #{n} kept, {na} has an agent again or cannot be read")
                continue
        if mode != "apply" or not apply:
            out["would"].append((n, label, since))
        elif len(out["released"]) >= cap:
            out["deferred"].append((n, label, since))
        else:
            fresh = fresh_comments(repo, n)  # the cache may be minutes old: the claim must still be this one
            now_who = ds.claimant(fresh) if fresh is not None else None
            if not now_who or now_who["session"] != who["session"] or any(
                    DEAD_CLAIM_MARK + dead_claim_key(label, claim_id) in c["body"] for c in fresh):
                continue
            facts = claim_facts(ds, fresh, "")
            if facts.get("claim_id") != claim_id or (facts["last_at"] or 0) != since:
                continue
            if any(a in names for a in facts.get("aliases", [])):
                out["alive"] += 1
                continue
            body = (no_agent_comment(who, label, claim_id, noagent["due"][na],
                                     no_agent_handoff(fresh, who["session"], na, claim_id),
                                     pause_resume(cfg, na, who["session"]), no_agent_branches(cfg, who["session"]),
                                     oracle_brief(repo, n, cfg, now), tmux_name=na) if na
                    else dead_claim_comment(who, label, claim_id, since, oracle_brief(repo, n, cfg, now)))
            if comment((repo, str(n)), body):
                out["released"].append((n, label, since))
                if na:
                    na_would.setdefault(na, []).append(n)
                cache.get(str(n), {})["updated"] = ""  # our own comment moved the issue: read it again
            else:
                out["notes"].append(f"dead claims: could not post the release on #{n}")
    try:
        cache_path.write_text(json.dumps(cache))
    except OSError:
        pass
    if na_mode != "off":
        grace = cfg.get("NO_AGENT_GRACE_HOURS") or DEFAULTS["NO_AGENT_GRACE_HOURS"]
        verb = "released" if na_mode == "apply" and mode == "apply" and apply else "would release"
        per = "; ".join(f"{x} ({len(na_held.get(x, []))} card(s)): "
                        + (", ".join(f"#{c}" for c in sorted(na_would.get(x, []))) or "none due")
                        for x in sorted(na_due)) or "none"
        out["no_agent"] = {k: sorted(v) for k, v in na_would.items()}
        out["notes"].append(
            f"no-agent release ({na_mode}): {verb} {sum(map(len, na_would.values()))} card(s) of "
            f"{len(na_would)} session(s), counted before check-by holds; sessions past the {grace} h grace with the cards "
            f"they hold: {per}; under the grace: {', '.join(sorted(noagent['young'])) or 'none'}")
    return out


def bare_tmux_sessions(cfg, now, table=None):
    """[(name, session id, idle hours)] of the tmux sessions to close: unattached, every window quiet BARE_TMUX_HOURS
    (session_activity moves only on input, window_activity on output), every pane an idle shell or a `sleep N` placeholder
    (PLACEHOLDER_RE: the pane's own process, never a shell's child) with no descendant in one ps snapshot and no never-kill pid, not PROTECT or NEVER_CLOSE. None when tmux cannot say; a ps that fails
    raises, so nothing is closed on a guess."""
    rc, out = tmux("list-panes", "-a", "-F", "#{session_name}\t#{session_id}\t#{session_attached}\t"
                   "#{session_activity}\t#{window_activity}\t#{pane_pid}\t#{pane_current_command}")
    if rc != 0:
        return None
    by = {}
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) == 7:
            by.setdefault((f[0], f[1]), []).append(f)
    hours = float(cfg.get("BARE_TMUX_HOURS", "6"))
    keep = never_kill_pids(cfg)
    found = []
    for (name, sid), panes in sorted(by.items()):
        try:
            attached = int(panes[0][2])
            activity = max(max(int(p[3]), int(p[4])) for p in panes)
            pids = [int(p[5]) for p in panes]
        except ValueError:
            continue
        idle = (now - activity) / 3600
        if attached or idle < hours or protected(cfg, name) or never_close({"tmux": name}, cfg):
            continue
        if not all(p[6].strip().lower() in BARE_SHELLS | {"sleep"} for p in panes):
            continue
        table = ps_table() if table is None else table
        if any(pid not in table or pid in keep or descendants(table, pid) for pid in pids):
            continue
        if not all(p[6].strip().lower() in BARE_SHELLS or PLACEHOLDER_RE.fullmatch(table[int(p[5])][2].strip()) for p in panes):
            continue
        found.append((name, sid, idle))
    return found


def close_bare_tmux(cfg, now, apply, found=False):
    """Kill the sessions bare_tmux_sessions() names (apply), or list them. Returns report notes. `found`: the list a caller
    already read (None: tmux was not readable)."""
    mode = cfg.get("BARE_TMUX", DEFAULTS["BARE_TMUX"])
    if mode == "off":
        return []
    found = bare_tmux_sessions(cfg, now) if found is False else found
    if found is None:
        return ["bare tmux: tmux not readable; closed nothing"]
    notes = []
    for name, sid, idle in found:
        if mode != "apply" or not apply:
            notes.append(f"bare tmux: would close {name} (idle {idle:.1f} h, only an idle shell)")
            continue
        # `found` may be minutes old: tmux and ps are read again right before each kill (as before #11279, when the
        # list was read at kill time), and only a session still a candidate is closed.
        again = bare_tmux_sessions(cfg, time.time())
        if not again or not any(s == sid and n == name for n, s, _ in again):
            notes.append(f"bare tmux: kept {name} (no longer a candidate at close time)")
        elif tmux("kill-session", "-t", sid)[0] == 0:
            notes.append(f"bare tmux: closed {name} (idle {idle:.1f} h, only an idle shell)")
        else:
            notes.append(f"bare tmux: could not close {name}")
    return notes


def read_tmux_ids():
    """The ids of the live tmux sessions, or None when tmux cannot say."""
    rc, out = tmux("list-sessions", "-F", "#{session_id}")
    return {x for x in out.split() if x.startswith("$")} if rc == 0 else None


# ---------- background sessions (stima-api#11279) ----------
# The `loop #N ...` sessions the stranded-step dispatcher and event-router start with `claude --bg` are workers of the
# Claude Code daemon. Its own 60-minute idle retire skipped every one with a Remote Control bridge (42 of 42), so they sat
# for hours, blocked on a weekly limit or done, each burning CPU. Identity is the daemon's roster (pid, start time) and
# the job's own state file, never argv (`--bg-spare` cannot tell a spare from a claimed session). A spare is not in the
# roster and is never touched. The stop is `claude stop <short>`, which keeps the transcript: never a signal.
ROSTER = HOME / ".claude" / "daemon" / "roster.json"
BG_LIMIT_RE = re.compile(r"rate limited|weekly limit|usage limit|hit your [\w ]*limit", re.I)


def bg_attach_targets(table):
    """The session ids or shorts some `claude attach <target>` process holds."""
    out = set()
    for _, (_, _, command) in table.items():
        try:
            args = shlex.split(command)
        except ValueError:
            continue
        if len(args) >= 3 and CLAUDE_CMD.search(args[0]) and args[1] == "attach":
            out.add(args[2])
    return out


def bg_judge(short, worker, job, table, attach, cfg, now):
    """(why it may stop, "") or ("", why it is kept) for one roster worker and its job state (None: unreadable)."""
    if not isinstance(worker, dict) or not isinstance(job, dict):
        return "", "unknown:unreadable"
    pid, start = worker.get("pid"), " ".join(str(worker.get("procStart") or "").split())
    if not isinstance(pid, int) or pid not in table or table[pid][1] != start:
        return "", "unknown:pid-or-start-changed"
    name = str(job.get("name") or "")
    def names(key):
        return [p.strip() for p in cfg.get(key, DEFAULTS[key]).split(",") if p.strip()]
    allow, never = names("BG_STOP_NAMES"), names("BG_STOP_NEVER")
    full = any(fnmatch.fnmatch(name.lower(), p.lower()) for p in allow)
    # stima-api#12453: a name only BG_IDLE_WORKING_NAMES holds is judged by the idle-working rule alone
    if not name or not (full or any(fnmatch.fnmatch(name.lower(), p.lower()) for p in names("BG_IDLE_WORKING_NAMES"))):
        return "", "not-allowlisted"
    if any(fnmatch.fnmatch(name.lower(), p.lower()) for p in never) or protected(cfg, name) \
            or never_close({"name": name}, cfg):
        return "", "protected"
    sid = str(job.get("sessionId") or worker.get("sessionId") or "")
    if any(t == short or t == sid or (len(t) >= 8 and sid.startswith(t)) for t in attach):
        return "", "attached"
    if job.get("pinned") or worker.get("pinned"):
        return "", "pinned"
    if never_kill_pids(cfg) & {pid, *(p for p, _ in descendants(table, pid))}:
        return "", "never-kill"
    # Work the state word does not show (2026-12-02, live): `loop #7823` sat `working` for hours with tempo `active` and
    # inFlight {"tasks": 1, "kinds": ["local_bash"]}, a background `gh run watch`; a `done` job can have a prompt queued.
    flight = job.get("inFlight")  # absent is unknown, not idle
    if not isinstance(flight, dict):
        return "", "unknown:inFlight"
    try:
        busy = [k for k in ("tasks", "queued") if int(flight.get(k) or 0) > 0]
        busy += ["queued"] if int(job.get("queued") or 0) > 0 else []
    except (TypeError, ValueError):
        return "", "unknown:inFlight"
    # stima-api#12453: a queued prompt with no task keeps the job only while its transcript moves; past
    # BG_IDLE_WORKING_MINUTES it is judged as idle working (2026-12-17 live: `loop #13287 new`, queued 1, 4135 min)
    stale = bg_idle_working(pid, worker, sid, table, cfg, now)[0] if set(busy) == {"queued"} else ""
    if busy and not stale:
        return "", "in-flight:" + ",".join(sorted(set(busy)))
    if job.get("tempo") == "active":
        return "", "tempo:active"
    # The REPL's own session file (~/.claude/sessions/<replPid>.json) must say idle too, when the roster names one.
    repl = worker.get("replPid")
    if repl is not None:
        rstart = " ".join(str(worker.get("replProcStart") or "").split())
        if not isinstance(repl, int) or repl not in table or table[repl][1] != rstart:
            return "", "unknown:repl-pid-or-start-changed"  # a reused pid's session file is another session's
        try:
            sf = json.loads((SESSIONS_DIR / f"{int(repl)}.json").read_text())
            status = sf.get("status") if isinstance(sf, dict) else None
        except (OSError, ValueError, TypeError):
            return "", "unknown:session-file"
        if status != "idle":
            return "", f"session-status:{status}"
    state = job.get("state")
    if not full and state != "working":  # between turns such a job is `done` and idle while it waits for CI or a merge
        return "", f"idle-working-only:state {state}"
    # a queued prompt makes a candidate only of a state the path without one accepts: a `blocked` job waits on a person
    # (a permission, a question) whatever its queue, and an unknown or missing state is a doubt (review of 5042292)
    if stale:
        accepted = state in ("done", "failed", "working") or (
            state == "blocked" and BG_LIMIT_RE.search(f"{job.get('needs') or ''} {job.get('detail') or ''}"))
        return (f"{stale}, prompt queued", "") if accepted else ("", f"state {state}")
    if state in ("done", "failed"):
        return f"state {state}", ""
    if state == "blocked" and BG_LIMIT_RE.search(f"{job.get('needs') or ''} {job.get('detail') or ''}"):
        return "blocked on a usage limit", ""
    if state == "working":
        return bg_idle_working(pid, worker, sid, table, cfg, now)
    return "", f"state {state}"


BG_IDLE_PREFIX = "idle working "
BG_TAIL_BYTES = 1 << 20
BG_SCAN_SECONDS = 20  # the most one pending-wakeup scan may take; a cut scan keeps the session


TURN_ROWS = ("user", "assistant")


def last_turn_at(path):
    """The newest `timestamp` of a `user` or `assistant` row in the last BG_TAIL_BYTES of a transcript, or None when
    no such row there carries one in the UTC form the harness writes (`...Z`; another zone would be read hours off).
    The file's own time is not a turn's: the harness appends rows with no timestamp (`mode`, `permission-mode`,
    `session-owner`) to an idle session (stima-api#14014). A row of another type is not a turn either, whatever its
    timestamp: the harness writes a `system` notice ("Remote Control disconnected") to every session at once, and
    two idle sessions read as in use for it (stima-api#14027). The `user` row a `/rename` typed into every pane
    leaves (system_input) is not a turn for the same reason."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - BG_TAIL_BYTES))
            lines = f.read().splitlines()
    except OSError:
        return None
    newest = 0
    for line in lines[1 if size > BG_TAIL_BYTES else 0:]:  # a first row the tail cut is not a row
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(entry, dict) and entry.get("type") in TURN_ROWS and not system_input(entry)
                and isinstance(at := entry.get("timestamp"), str) and at.endswith("Z")):
            newest = max(newest, ts(entry))
    return newest or None


def bg_idle_working(pid, worker, sid, table, cfg, now):
    """(why, "") for a `working` worker with no live child and no turn in its transcript for BG_IDLE_WORKING_MINUTES,
    else ("", why kept). Every doubt keeps it (stima-api#13464)."""
    mode = cfg.get("BG_IDLE_WORKING", DEFAULTS["BG_IDLE_WORKING"])
    if mode not in ("shadow", "apply"):
        return "", "state working"
    try:
        bound = float(cfg.get("BG_IDLE_WORKING_MINUTES") or DEFAULTS["BG_IDLE_WORKING_MINUTES"])
    except ValueError:
        return "", "unknown:idle-bound"
    if not 0 < bound < float("inf"):
        return "", "unknown:idle-bound"
    repl = worker.get("replPid")
    kids = [p for p, _ in descendants(table, pid) if p != repl]
    if kids:
        return "", "working:child-process"
    path = transcript_path(sid) if sid else None
    turn = last_turn_at(path) if path else None
    if turn is None:
        return "", "unknown:transcript"
    idle = (now - turn) / 60
    if idle < bound:
        return "", "working:transcript-recent"
    # a subagent or workflow runs inside the claude process and writes its own transcript: the session's shows no turn
    # and the process no child while it works (stima-api#14027)
    if subagent_activity(sid, now, bound):
        return "", "working:subagent"
    # stima-api#14019: a session that ended its turn on a wakeup or holds a cron has no child and no turn while it waits
    try:
        facts = transcript_facts(path, now, time.monotonic() + BG_SCAN_SECONDS, _SCAN.get("cache"))
    except (OSError, ValueError, TypeError, KeyError):
        return "", "unknown:transcript"
    if facts.get("scan_unread"):
        return "", "unknown:scan-unread"
    if facts.get("asking"):  # the last turn asks a person (AskUserQuestion) and waits for the answer
        return "", "waiting:asking"
    if facts.get("loop"):
        return "", "working:wakeup-pending"
    if facts.get("crons", 0) > 0:
        return "", "working:cron-pending"
    return f"{BG_IDLE_PREFIX}{idle:.0f} min, no child process, no transcript turn for {bound:g} min", ""


def read_roster():
    """The daemon roster's workers {short: worker}, or None when it cannot be read."""
    try:
        workers = json.loads(ROSTER.read_text())["workers"]
        return workers if isinstance(workers, dict) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_job(cfg, short):
    try:
        return json.loads((Path(os.path.expanduser(cfg.get("JOBS_DIR") or DEFAULTS["JOBS_DIR"])) / str(short)
                           / "state.json").read_text())
    except (OSError, ValueError):
        return None


def bg_stop_candidates(cfg, now, table=None, only=None, judged=None):
    """([(short, name, why)] to stop, {short alive in the roster: name}), or (None, None) when the roster is unreadable.
    `only`: judge that short alone. `judged`: a dict that gets {session id: bg_judge()'s answer}, for the report.
    Read-only."""
    workers = read_roster()
    if workers is None:
        return None, None
    table = ps_table() if table is None else table
    attach = bg_attach_targets(table)
    found, alive = [], {}
    for short, worker in sorted(workers.items()):
        if only is not None and str(short) != only:
            continue
        job = read_job(cfg, short)
        name = str(job.get("name") or "") if isinstance(job, dict) else ""
        alive[str(short)] = name
        why, kept = bg_judge(str(short), worker, job, table, attach, cfg, now)
        if why:
            found.append((str(short), name, why))
        sid = next((str(x["sessionId"]) for x in (job, worker) if isinstance(x, dict) and x.get("sessionId")), "")
        if judged is not None and sid:
            judged[sid] = (why, kept)
    return found, alive


def claude_bin():
    return shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")


def log_bg_stop(cfg, now, short, name, sid, why):
    """One closed-sessions row per stopped background session (stima-api#14027): the id, the name, the reason as judged
    at stop time and the resume line. A stop that wrote nowhere left nothing to read when it was judged afterwards."""
    log = Path(os.path.expanduser(cfg["CLOSED_LOG"]))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    sid = sid if SID_RE.fullmatch(sid or "") else ""
    who = sid or short
    resume = f"claude --resume {sid}" if sid else f"claude --resume <sid> (roster short id {short})"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as fh:
            fh.write(f"\n## {stamp} session-reaper bg stop (resume: {resume})\n"
                     f"- {who} {' '.join(name.split())} — {' '.join(why.split())} <!-- close: at={at} reason=bg-stop -->\n")
    except OSError:
        pass


def stop_bg(cfg, now, apply, found, counts=None):
    """Stop (BG_STOP=apply on an applying live run) or list the bg_stop_candidates() sessions, at most BG_STOP_MAX.
    An `idle working` candidate while BG_IDLE_WORKING is not apply is listed only: it takes no place under the cap and
    is never stopped, also when the judgement at stop time is the one that calls it idle. Returns (notes, number
    stopped); `counts["idle"]` gets how many of the stopped were `idle working`."""
    mode = cfg.get("BG_STOP", DEFAULTS["BG_STOP"])
    if mode == "off":
        return [], 0
    if found is None:
        return ["bg stop: daemon roster unreadable; stopped nothing"], 0
    cap = int(cfg.get("BG_STOP_MAX") or DEFAULTS["BG_STOP_MAX"])
    idle_listed = cfg.get("BG_IDLE_WORKING", DEFAULTS["BG_IDLE_WORKING"]) != "apply"
    notes, stopped, taken = [], 0, 0
    for short, name, why in found:
        if idle_listed and why.startswith(BG_IDLE_PREFIX):
            notes.append(f"bg stop: would stop {short} {name} ({why})")
            continue
        taken += 1
        if taken > cap:
            notes.append(f"bg stop: deferred {short} {name} (per-round cap {cap})")
            continue
        if mode != "apply" or not apply:
            notes.append(f"bg stop: would stop {short} {name} ({why})")
            continue
        # `found` was read minutes ago (the sweep and the dead-claim pass ran since): roster, job state and ps are read
        # again and the job judged again right before the stop; only a candidate still a candidate is stopped.
        ids = {}
        again, _ = bg_stop_candidates(cfg, time.time(), only=short, judged=ids)
        if not again:
            notes.append(f"bg stop: kept {short} {name} (no longer a candidate at stop time)")
        elif idle_listed and again[0][2].startswith(BG_IDLE_PREFIX):
            notes.append(f"bg stop: kept {short} {name} (idle working at stop time, and BG_IDLE_WORKING is not apply)")
        elif (rc := run([claude_bin(), "stop", short], 60)[0]) == 0:
            stopped += 1
            if counts is not None and again[0][2].startswith(BG_IDLE_PREFIX):
                counts["idle"] = counts.get("idle", 0) + 1
            log_bg_stop(cfg, now, short, name, next(iter(ids), ""), again[0][2])
            notes.append(f"bg stop: stopped {short} {name} ({again[0][2]})")
        else:
            notes.append(f"bg stop: could not stop {short} {name} (rc {rc})")
    return notes, stopped


# ---------- memory recycle (stima-api#14336) ----------
# The keep reasons that do not stop a recycle: the session comes straight back with its context, so nothing a close
# would lose is lost by them. Everything else keeps it, so a keep reason added later blocks by default.
MEM_RECYCLE_SOFT = ("idle:", "claim-unknown", "issue-unknown:", "issue-open:", "check-by-", "open-pr", "named-claim:",
                    "owed-step:", "uncommitted:", "unpushed:", "handoff-missing:")
FOOTPRINT_RE = re.compile(r"\[(\d+)\]:.*?\bFootprint:\s*(\d+(?:\.\d+)?)\s*(B|KB|MB|GB)\b")
FOOTPRINT_UNIT = {"B": 1, "KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30}
# Launch flags that take no value, and the ones that take several; a flag not named takes the one value after it. The
# flags of an earlier resume or continue are dropped, as is any prompt argument (it would be sent again). A permission
# flag is never carried: an unattended program does not choose a permission mode (mem_permission_block() decides
# whether a plain resume gives the session the mode it has).
LAUNCH_BOOL = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--chrome", "--no-chrome",
               "--ide", "--brief", "--bare", "--restricted", "--strict-mcp-config", "--disable-slash-commands",
               "-c", "--continue", "--fork-session"}
LAUNCH_VARIADIC = {"--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
                   "--mcp-config", "--betas", "--file"}
LAUNCH_DROP = {"-r", "--resume", "-c", "--continue", "--session-id", "--from-pr", "--fork-session",
               "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--permission-mode"}
BYPASS_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions")
SETTINGS = HOME / ".claude" / "settings.json"
MEM_RESTART_SECONDS = 20
MEM_STATE_DAYS = 3


def footprint_mb(pid, runner=None):
    """The physical footprint of one process in MB (1 MB = 2**20 bytes), compressed pages included, from
    `/usr/bin/footprint`; None when it fails or its output is not the shape read here. `ps` rss leaves the compressed
    pages out, which is what grows in a long session (measured 2026-12-22: pid 81576 rss 1,386 MB, footprint 3,009 MB).
    Measured 0.06-0.45 s a pid; `top -l 1 -pid` reads the same figure in 0.5 s."""
    rc, out = (runner or run)(["/usr/bin/footprint", "-f", "bytes", "--noCategories", "-p", str(pid)], 10)
    m = FOOTPRINT_RE.search(out) if rc == 0 else None
    if not m or int(m.group(1)) != pid:
        return None
    mb = float(m.group(2)) * FOOTPRINT_UNIT[m.group(3)] / (1 << 20)
    return mb if mb > 0 else None


def proc_argv(pid):
    """The argv of a running process of this user (macOS KERN_PROCARGS2), or None. ps joins the arguments with spaces,
    which loses a value that holds one. Never written to a report, a log or an exception."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        mib, size = (ctypes.c_int * 3)(1, 49, int(pid)), ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], "little")
        args = raw[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")[:argc]  # skip argc and the executable path
        return [a.decode("utf-8", "replace") for a in args] if argc and len(args) == argc else None
    except Exception:
        return None


def launch_args(argv):
    """The flags of `argv` (its own argv[0] left out) a restart keeps: every flag with its value, none of the resume,
    continue or session-id arguments, no positional prompt."""
    out, args, i = [], list(argv[1:]), 0
    while i < len(args):
        a, i = args[i], i + 1
        if a == "--":
            break
        if not a.startswith("-"):
            continue
        name, vals = a.split("=", 1)[0], []
        if "=" not in a and name not in LAUNCH_BOOL:
            while i < len(args) and not args[i].startswith("-"):
                vals.append(args[i])
                i += 1
                if name not in LAUNCH_VARIADIC:
                    break
        if name not in LAUNCH_DROP:
            out += [a, *vals]
    return out


def argv_permission_mode(argv):
    """The permission mode an argv asks for: `bypassPermissions` for either dangerous flag, the value of
    `--permission-mode` (`--permission-mode X` or `=X`), "" for none, None when the flags disagree."""
    modes, args = set(), list(argv[1:])
    for i, a in enumerate(args):
        if a in BYPASS_FLAGS:
            modes.add("bypassPermissions")
        elif a == "--permission-mode":
            modes.add(args[i + 1] if i + 1 < len(args) else "?")
        elif a.startswith("--permission-mode="):
            modes.add(a.split("=", 1)[1])
    return next(iter(modes)) if len(modes) == 1 else "" if not modes else None


def settings_default_mode(path=None):
    """`permissions.defaultMode` of the person's settings file and nothing else of it; "" when unreadable or absent."""
    try:
        mode = json.loads(Path(path or SETTINGS).read_text()).get("permissions", {}).get("defaultMode")
        return mode if isinstance(mode, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def mem_permission_block(argv, settings=None):
    """"" when a plain `claude --resume` gives the session the permission mode it has now, else why not. The launch
    flags unreadable, or asking for a mode the person's settings default is not, is a person's step."""
    if argv is None:
        return "launch flags unreadable"
    mode = argv_permission_mode(argv)
    if mode == "" or (mode is not None and mode == settings_default_mode(settings)):
        return ""
    return "a plain resume would change its permission mode; the default mode in settings is a person's step"


def mem_recycle_candidates(seen, cfg, footprint=None, argv_reader=None, settings=None):
    """[(footprint MB, session)], largest first: a foreground interactive session kept by MEM_RECYCLE_SOFT reasons alone
    (a session nothing keeps is the idle close's), idle MEM_RECYCLE_IDLE_MINUTES, not protected or NEVER_CLOSE, alone in
    a tmux session no client is attached to, at an empty prompt, and holding MEM_RECYCLE_MIN_MB or more. The cheap
    filters come first; a footprint that cannot be read makes no candidate. The argv is read only for a session that
    got here: `s["mem_flags"]` is what a restart carries, and `s["mem_blocked"]` is why it is not recycled ("" when it
    may be)."""
    footprint = footprint or footprint_mb
    argv_reader = argv_reader or proc_argv
    idle = float(cfg.get("MEM_RECYCLE_IDLE_MINUTES") or DEFAULTS["MEM_RECYCLE_IDLE_MINUTES"])
    floor = float(cfg.get("MEM_RECYCLE_MIN_MB") or DEFAULTS["MEM_RECYCLE_MIN_MB"])
    found = []
    for s, keep, outcome in seen:
        if (s.get("kind") == "bg" or s.get("unattached") or outcome == "error" or not keep or s["status"] != "idle"
                or s["idle_min"] < idle or not all(k.startswith(MEM_RECYCLE_SOFT) for k in keep)
                or protected(cfg, s["tmux"], s.get("name")) or never_close(s, cfg) or not s.get("pane")):
            continue
        state = pane_state(s["pane"])
        if not state or not state["alone"] or not empty_prompt(state) or state["session"] != s["tmux"]:
            continue
        rc, attached = tmux("display", "-p", "-t", s["pane"], "#{session_attached}")
        if rc != 0 or attached.strip() != "0":
            continue
        mb = footprint(s["pid"])
        if mb is not None and mb >= floor:
            argv = argv_reader(s["pid"])
            s["mem_blocked"] = mem_permission_block(argv, settings)
            s["mem_flags"] = launch_args(argv) if argv is not None else []
            found.append((mb, s))
    return sorted(found, key=lambda f: -f[0])


def mem_restart_up(name):
    """True when a claude process runs in the new tmux session `name` at two checks a second apart (a resume that
    fails exits within that time)."""
    seen = 0
    for _ in range(MEM_RESTART_SECONDS):
        time.sleep(1)
        rc, out = tmux("list-panes", "-s", "-t", "=" + name, "-F", "#{pane_pid}")
        pids = [int(x) for x in out.split() if x.isdigit()] if rc == 0 else []
        table = ps_table() if pids else {}
        seen = seen + 1 if any(claude_under(table, p) for p in pids) else 0
        if seen >= 2:
            return True
    return False


def _mem_mark(record, outcome, mb):
    """What the recycle did, in the record the close wrote: `restarted`, `restart-unconfirmed` or `not-restarted`."""
    try:
        rec = json.loads(record.read_text())
        rec["recycle"] = {"outcome": outcome, "before_mb": round(mb)}
        tmp = record.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n")
        tmp.replace(record)
    except (OSError, ValueError):
        pass


def mem_recycle(s, mb, cfg, now):
    """Close one candidate as reap() does and start it again with `claude --resume`: (closed, note, alerts). Its
    launch flags (`s["mem_flags"]`, never a permission flag) were read when it became a candidate. A restart that is
    not confirmed, or not made because the tmux session is still there, is an alert, never retried."""
    global IN_REAP
    IN_REAP = True
    try:
        outcome, fails = reap(s, cfg, now, recycle=True)
        if s.get("record"):
            mark_record(s["record"], outcome)
        who = f"{s['tmux']} ({s['sid'][:8]})"
        alerts = [f"mem recycle: {who}: {f}" for f in fails]
        if outcome != "reaped":
            return False, f"mem recycle: kept {who} ({outcome})", alerts
        resume = shlex.join([claude_bin(), *s["mem_flags"], "--resume", s["sid"]])
        # killed_session is False when claude's exit already took the pane (and its session) or only the pane was killed
        # (another window or pane held the session), so the session itself is asked: gone, or still there
        left = tmux("has-session", "-t", "=" + s["tmux"])[0] == 0
        up = False
        if not left:
            cwd = ["-c", s["cwd"]] if s.get("cwd") else []
            up = tmux("new-session", "-d", "-s", s["tmux"], *cwd, resume)[0] == 0 and mem_restart_up(s["tmux"])
        if s.get("record"):
            _mem_mark(s["record"], "restarted" if up else "restart-unconfirmed" if not left else "not-restarted", mb)
        if left:
            return True, f"mem recycle: closed {who} at {mb:.0f} MB, not restarted", [
                *alerts, f"mem recycle: {who} was closed at {mb:.0f} MB and not restarted: its tmux session is still "
                         f"there (another window or pane); start it by hand: claude --resume {s['sid']} in {s.get('cwd') or '?'}"]
        if not up:
            return True, f"mem recycle: closed {who} at {mb:.0f} MB, restart not confirmed", [
                *alerts, f"mem recycle: {who} was closed at {mb:.0f} MB and its restart is not confirmed (not retried); "
                         f"start it by hand: claude --resume {s['sid']} in {s.get('cwd') or '?'}"]
        mem_state_write(cfg, {**mem_state_read(cfg), s["sid"]: {"name": s["tmux"], "pid": s["pid"], "start": s["start"],
                                                                "mb": round(mb), "at": now}})
        return True, f"mem recycle: recycled {who} at {mb:.0f} MB, restarted with claude --resume", alerts
    finally:
        IN_REAP = False


def mem_state_path(cfg):
    return state_dir(cfg) / "mem-recycle.json"


def mem_state_read(cfg):
    """{session id: {name, pid, start, mb, at}} of the recycles whose result a later round has not reported."""
    try:
        data = json.loads(mem_state_path(cfg).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mem_state_write(cfg, data):
    path = mem_state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


def mem_recycled_notes(cfg, gathered, now, live, footprint=None):
    """`recycled <name>: <before> -> <after> MB` for each earlier recycle whose session id now runs under a new pid
    (reported once and dropped when `live`); an entry nobody saw again for MEM_STATE_DAYS is dropped."""
    state, notes, footprint = mem_state_read(cfg), [], footprint or footprint_mb
    for sid, e in list(state.items()):
        again = next((s for s in gathered if s.get("sid") == sid
                      and (s.get("pid"), s.get("start")) != (e.get("pid"), e.get("start"))), None)
        if again is not None:
            after = footprint(again["pid"])
            notes.append(f"recycled {e.get('name')}: {e.get('mb')} -> {'?' if after is None else f'{after:.0f}'} MB")
        if again is not None or now - (e.get("at") or 0) > MEM_STATE_DAYS * 86400:
            state.pop(sid)
    if live and len(state) != len(mem_state_read(cfg)):
        mem_state_write(cfg, state)
    return notes


def mem_recycle_round(cfg, now, seen, gathered, apply, live, footprint=None, argv_reader=None, settings=None):
    """(candidates, recycled, notes, alerts) of one round. Every candidate is a line, a non-recyclable one with its
    reason; only MEM_RECYCLE=apply in a run that applies on the live policy closes anything, at most MEM_RECYCLE_MAX of
    the recyclable ones, largest footprint first."""
    mode = cfg.get("MEM_RECYCLE", DEFAULTS["MEM_RECYCLE"])
    if mode == "off":
        return [], 0, [], []
    notes = mem_recycled_notes(cfg, gathered, now, live, footprint)
    found = mem_recycle_candidates(seen, cfg, footprint, argv_reader, settings)
    notes += [f"mem recycle: candidate {s['tmux']} {s['sid'][:8]} {mb:.0f} MB idle {s['idle_min']:.0f} min"
              + (f" (not recycled: {s['mem_blocked']})" if s["mem_blocked"] else "") for mb, s in found]
    cap, acted, alerts = int(cfg.get("MEM_RECYCLE_MAX") or DEFAULTS["MEM_RECYCLE_MAX"]), 0, []
    for mb, s in [f for f in found if not f[1]["mem_blocked"]] if mode == "apply" and apply and live else ():
        if acted >= cap:
            break
        closed, note, bad = mem_recycle(s, mb, cfg, now)
        acted += closed
        notes.append(note)
        alerts += bad
    return found, acted, notes, alerts


# ---------- close paths and alerts (stima-api#11279) ----------
# A report that says `would-close` reads like work done. Every round states, per close path, whether it acts or only
# reports and how many candidates it had, and an alert fires when a path that only reports keeps having candidates.
ALERTS_FILE = "session-reaper-alerts.json"


def path_rows(cfg, apply, seen, bare, bare_closed, bg, bg_stopped, exiting_closed=0, bg_idle_stopped=0, mem=(), mem_acted=0):
    """{path: (mode, candidates, acted)} for this round. IDLE is the base close (every gate passes: a reap);
    EXITING_SHELL is recover_exiting()'s close of the bare shell an unconfirmed `exiting` record left."""
    def mode(key):
        m = cfg.get(key, DEFAULTS.get(key, "off"))
        return m if m != "apply" or apply else "apply (report-only run)"
    closable = [o for s, keep, o in seen if not keep and o != "error"]
    # BG_IDLE_WORKING stops only through BG_STOP's own stop, so it acts only while both are apply.
    idle = sum(why.startswith(BG_IDLE_PREFIX) for _, _, why in bg or ())
    idle_mode = mode("BG_IDLE_WORKING" if cfg.get("BG_STOP", DEFAULTS["BG_STOP"]) == "apply" else "BG_STOP")
    return {
        "IDLE": ("apply" if apply else "report-only", len(closable), sum(o.startswith("reaped") for o in closable)),
        "DONE_GRACE": (mode("DONE_GRACE"), sum(bool(s.get("done_grace_shadow")) for s, _, _ in seen), 0),
        "STATE_DONE": (mode("STATE_DONE"), sum(bool(s.get("state_shadow")) for s, _, _ in seen),
                       sum(bool(s.get("state_close")) and o.startswith("reaped") for s, _, o in seen)),
        "ORACLE_NOT_MINE": (mode("ORACLE_NOT_MINE"), sum(bool(s.get("oracle_not_mine_shadow")) for s, _, _ in seen),
                            sum(bool(s.get("oracle_not_mine")) and not s.get("state_close") and not s.get("done_release_close")
                                and o.startswith("reaped") for s, _, o in seen)),  # close_info()'s `not-mine`
        "DONE_RELEASE": (mode("DONE_RELEASE"), sum(bool(s.get("done_release_shadow")) for s, _, _ in seen),
                         sum(bool(s.get("done_release_close")) and o.startswith("reaped") for s, _, o in seen)),
        "SHADOW_VERDICT": ("report-only", sum(bool(s.get("would_close")) for s, _, _ in seen), 0),
        "BARE_TMUX": (mode("BARE_TMUX"), len(bare or ()), bare_closed),
        "BG_STOP": (mode("BG_STOP"), len(bg or ()) - idle, bg_stopped - bg_idle_stopped),
        "BG_IDLE_WORKING": (idle_mode, idle, bg_idle_stopped),
        "EXITING_SHELL": ("apply" if apply else "report-only", exiting_closed, exiting_closed),
        "MEM_RECYCLE": (mode("MEM_RECYCLE"), len(mem or ()), mem_acted),
    }


def path_lines(rows):
    return [f"- {p}: {m}; candidates {c}; acted {a}" + (" (reports only, closes nothing)" if m != "apply" and c else "")
            for p, (m, c, a) in rows.items()]


def done_alive(seen, cfg, now, unknown=None):
    """`tmux (sid)` of interactive sessions alive DONE_ALERT_HOURS after their own SESSION-DONE reply (nobody prompted
    them since) with every claim CLOSED, not PROTECT: the sessions this reaper exists to close. Such a session whose
    cards include one gh cannot read (and none open) goes to `unknown` {key: label} instead: round_alerts() alerts
    once that card has stayed unknown DONE_ALERT_HOURS, or a card-unknown keep would hold it forever unseen."""
    hours = float(cfg.get("DONE_ALERT_HOURS") or DEFAULTS["DONE_ALERT_HOURS"])
    out = []
    for s, _, outcome in seen:
        if (outcome.startswith("reaped") or s.get("kind") == "bg" or protected(cfg, s["tmux"], s.get("name"))
                or never_close(s, cfg)):
            continue
        if not said_done(s) or now - (s.get("text_at") or now) < hours * 3600:
            continue
        cards = {(r, n): claim_card_state(r, n, s["sid"], cfg) for r, n in s.get("claims") or ()}
        label = f"{s['tmux']} ({s['sid'][:8]}, SESSION-DONE {(now - s['text_at']) / 3600:.1f} h ago)"
        if all(c in ("closed", "released", "none") for c in cards.values()):
            out.append(label)
        elif unknown is not None and "open" not in cards.values():
            for (r, n), c in cards.items():
                if c == "unknown":
                    unknown[f"{s['sid']} {r}#{n}"] = f"{label} card {r}#{n}"
    return out


# Keeps that are unsaved or running work, which excuse a session alive past its SESSION-DONE (done_held_rows()).
EXCUSED_KEEPS = ("uncommitted:", "unpushed:", "shell-child", "subagent-active", "loop-pending", "scheduled-task", "status:")


def done_held_rows(seen, cfg, now):
    """The `done_held` list of sessions.json (stima-api#12453): one row per interactive session alive more than
    DONE_ALERT_HOURS after its own SESSION-DONE with no claimed card open (done_alive()'s set, but a protected, floor or
    NEVER_CLOSE name is listed too): {tmux, sid (8), hours, keeps, excused}. A row also carries `release_kept`, the gate
    that kept the session out of DONE_RELEASE (done_release_keeps()), when one did. `excused` is true when a keep is unsaved or
    running work, or the name is one no path closes; otherwise false when every card reads closed, released or none,
    and null when a card cannot be read (its `card-unknown:#N` is in `keeps`). A reader counts every row whose
    `excused` is not true, a null as held. Card states come only from what the sweep already read (claim_card_state()
    with `cached`: done_alive() read the same cards this round), so the list costs no GitHub read in any mode."""
    hours = float(cfg.get("DONE_ALERT_HOURS") or DEFAULTS["DONE_ALERT_HOURS"])
    out = []
    for s, keep, outcome in seen:
        if outcome.startswith("reaped") or s.get("kind") == "bg" or not said_done(s) \
                or now - (s.get("text_at") or now) < hours * 3600:
            continue
        cards = [(n, claim_card_state(r, n, s["sid"], cfg, cached=True)) for r, n in s.get("claims") or ()]
        if any(c == "open" for _, c in cards):
            continue
        unknown = [f"card-unknown:#{n}" for n, c in cards if c not in ("closed", "released", "none")]
        names = protected(cfg, s["tmux"], s.get("name")) or never_close(s, cfg)
        excused = True if names or any(k.startswith(EXCUSED_KEEPS) for k in keep) else None if unknown else False
        out.append({"tmux": s["tmux"], "sid": s["sid"][:8], "hours": round((now - s["text_at"]) / 3600, 1),
                    "keeps": [*keep, *(k for k in unknown if k not in keep)], "excused": excused,
                    **({"release_kept": list(s["done_release_held"])} if s.get("done_release_held") else {})})
    return out


def write_done_held(rows):
    """Add the `done_held` list to the sessions.json produce_state() wrote this run (nothing written: nothing added, and
    a reader then finds no list, never an empty one)."""
    path = STATE_WRITTEN[0] if STATE_WRITTEN else None
    if path is None:
        return
    ss, _ = load_session_state()
    doc = json.loads(Path(path).read_text())
    doc["done_held"] = rows
    ss.write(doc, path)


def round_alerts(cfg, rows, alive_done, sdir, now, persist, unknown=None):
    """(alert lines this round, the ones due to send). The streak counters live in sdir/ALERTS_FILE and move only when
    `persist` (the live policy's own run); a preview judges this round alone. Each alert is sent again at most every
    ALERT_REPEAT_HOURS while it holds; the lines are logged every round."""
    path = sdir / ALERTS_FILE
    try:
        data = json.loads(path.read_text()) if persist else {}
        if not isinstance(data, dict):
            raise ValueError("shape")
    except (OSError, ValueError):
        data = {}
    # zero-reap: the paths that act (mode apply) had candidates and closed none. A report-only row (SHADOW_VERDICT, a
    # preview) can never close anything, so it would hold the alert for good; the shadow paths have their own alert.
    # MEM_RECYCLE counts candidates a person's step holds (a permission mode): a standing one is no failure to close
    candidates = sum(c for p, (m, c, _) in rows.items() if m == "apply" and p != "MEM_RECYCLE")
    acted = sum(a for p, (m, _, a) in rows.items() if m == "apply" and p != "MEM_RECYCLE")
    zero = int(data.get("zero_streak") or 0) + 1 if candidates and not acted else 0
    shadow = data.get("shadow_streak") if isinstance(data.get("shadow_streak"), dict) else {}
    shadow = {p: int(shadow.get(p) or 0) + 1 for p, (m, c, _) in rows.items()
              if p in SHADOW_SOURCES and m == "shadow" and c}
    hours = float(cfg.get("DONE_ALERT_HOURS") or DEFAULTS["DONE_ALERT_HOURS"])
    since = data.get("card_unknown_since") if isinstance(data.get("card_unknown_since"), dict) else {}
    since = {k: since[k] if isinstance(since.get(k), (int, float)) else now for k in unknown or {}}
    stale = [unknown[k] for k in sorted(since) if now - since[k] >= hours * 3600]
    lines = {}
    if stale:
        lines["card-unknown"] = (f"{len(stale)} card(s) unreadable over {cfg.get('DONE_ALERT_HOURS') or 2} h on "
                                 f"sessions done since: {', '.join(stale)}")
    if alive_done:
        lines["done-alive"] = (f"{len(alive_done)} session(s) alive over {cfg.get('DONE_ALERT_HOURS') or 2} h after "
                               f"SESSION-DONE with every claim closed: {', '.join(alive_done)}")
    if zero >= 2:
        lines["zero-reap"] = f"{zero} rounds in a row closed nothing while {candidates} candidate(s) existed"
    for p, n in sorted(shadow.items()):
        if n >= 2:
            lines[f"shadow-{p}"] = (f"{p} is {rows[p][0]} and had candidates {n} rounds in a row "
                                    f"({rows[p][1]} now): it reports, it closes nothing")
    sent = data.get("sent") if isinstance(data.get("sent"), dict) else {}
    repeat = float(cfg.get("ALERT_REPEAT_HOURS") or DEFAULTS["ALERT_REPEAT_HOURS"]) * 3600
    due = [k for k in lines if not isinstance(sent.get(k), (int, float)) or now - sent[k] >= repeat]
    if persist:
        data.update(zero_streak=zero, shadow_streak=shadow, card_unknown_since=since,
                    sent={**{k: v for k, v in sent.items() if k in lines}, **{k: now for k in due}})
        sdir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1) + "\n")
        os.replace(tmp, path)
    return list(lines.values()), [lines[k] for k in due]


def dead_claim_lines(res, stamp=lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))):
    lines = [f"released #{n}: session {label} not in the live session list since {stamp(t)}" for n, label, t in res["released"]]
    lines += [f"would release #{n}: session {label} not in the live session list since {stamp(t)}" for n, label, t in res["would"]]
    lines += [f"deferred #{n}: session {label} (per-run cap)" for n, label, t in res["deferred"]]
    lines += [f"waiting #{n}: session {label} dead, last heard {stamp(t)} (under the grace)" for n, label, t in res["young"]]
    return lines


# ---------- main ----------

def report_line(s, keep, outcome):
    wt = ",".join(w["path"].name for w in s["owned"]) or "-"
    issues = ",".join(s.get("claim_marks") or [f"#{n}" for _, n in s["claims"]]) or "-"
    plan = f"pid {s['pid']}+{s['descendants']} desc; tmux {s['tmux']}; worktrees {wt}"
    background_only = "yes" if keep and set(keep) <= BACKGROUND_ONLY else "-"
    new_only = "yes" if keep and all(k.startswith(NEW_GATES) for k in keep) else "-"
    why = [f"would-close: {s['would_close']}"] if s.get("would_close") else []
    why += ["would-close: done grace (shadow)"] if s.get("done_grace_shadow") else []
    nm = s.get("oracle_not_mine_shadow") or s.get("oracle_not_mine") or {}
    why += [("would-close: " if s.get("oracle_not_mine_shadow") else "") + "oracle:not-mine "
            + "; ".join(f"#{n} {_cell(w, 120)}" for n, w in nm.items())
            + (" (shadow)" if s.get("oracle_not_mine_shadow") else "")] if nm else []
    why += ["FALSE_WAITING: " + ",".join(s["false_waiting"])] if s.get("false_waiting") else []
    why += [f"would-close: state DONE ({s['state_shadow']} shadow)"] if s.get("state_shadow") else []
    why += [f"state DONE ({s['state_close']} apply)"] if s.get("state_close") else []
    why += [f"would-close: done release (shadow): overrode {_cell(', '.join(s['done_release_shadow']['overrode']), 160)}"
            + (f"; cards {', '.join('#' + n for n in s['done_release_shadow']['cards'])}"
               if s["done_release_shadow"]["cards"] else "")] if s.get("done_release_shadow") else []
    why += [f"done release (apply): overrode {_cell(', '.join(s['done_release_close']['overrode']), 160)}"
            + (f"; cards {', '.join('#' + n for n in s['done_release_close']['cards'])}"
               if s["done_release_close"]["cards"] else "")] if s.get("done_release_close") else []
    why += [f"done release error: {_cell(s['done_release_error'], 120)}"] if s.get("done_release_error") else []
    why += [f"done release kept: {_cell(', '.join(s['done_release_held']), 120)}"] if s.get("done_release_held") else []
    why += [f"state DONE held: {_cell(s['state_held'], 120)}"] if s.get("state_held") else []
    why += [f"state error: {_cell(s['state_error'], 120)}"] if s.get("state_error") else []
    why += ["fresh brief changed: " + ",".join(f"#{n}" for n in s["brief_changed"])] if s.get("brief_changed") else []
    if s.get("claim_why"):  # name why no claim was found
        keep = [f"claim-unknown({s['claim_why']})" if k == "claim-unknown" else k for k in keep]
    blocked = [", ".join(f"blocked: #{n}" for n in s["blocked"])] if s.get("blocked") else []
    since = " (since last activity; system input ignored)" if s.get("idle_from") else ""
    return (f"| {s['tmux']} | `{s['sid'][:8]}` | {s['status']} {s['idle_min']:.0f}m{since} | {issues} | "
            f"{outcome} | {', '.join([*keep, *why, *blocked]) or '-'} | {background_only} | {new_only} | {plan} |")


def skipped_why(label, why, judged):
    """`kind:bg` with what bg_judge() said of that session this round, when it judged it (stima-api#14014)."""
    stop, kept = (judged or {}).get((SKIPPED_INFO.get(label) or {}).get("full_sid")) or ("", "")
    if why != "kind:bg" or not (stop or kept):
        return why
    return f"{why}: stop candidate, {stop}" if stop else f"{why}: kept, {kept}"


def unjudged_line(label, why, judged=None):
    """A live session gather did not return (a background session, a missing pane): listed, never acted on."""
    i = SKIPPED_INFO.get(label) or {"name": label, "sid": "-", "status": "-", "idle_min": None, "pid": "-"}
    idle = "?" if i["idle_min"] is None else f"{i['idle_min']:.0f}"
    return (f"| {i['name']} | `{i['sid']}` | {i['status']} {idle}m | - | unjudged | {skipped_why(label, why, judged)} "
            f"| - | - | pid {i['pid']}; never acted on |")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--apply", action="store_true", help="reap (default: report only, unless APPLY=1)")
    ap.add_argument("--only", help="consider only this tmux session")
    ap.add_argument("--idle-minutes", help="override IDLE_MINUTES")
    ap.add_argument("--dead-claims-only", action="store_true",
                    help="run only the dead-claim pass (stima-api#7527): list the claims it would release; post them "
                         "only with --apply (the config's APPLY is ignored here)")
    ap.add_argument("--bg-stop-only", action="store_true",
                    help="run only the background-worker stop (BG_STOP, stima-api#13464): what resource-watch.sh starts "
                         "under memory pressure, so a finished worker does not hold memory until the next full round; "
                         "no report, no shadow round, no alert")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    cfg["_routes"] = read_routes(cfg) if cfg.get("DISPATCH_FILE") else {}
    if args.idle_minutes is not None:
        cfg["IDLE_MINUTES"] = args.idle_minutes
    apply = args.apply or cfg["APPLY"] == "1"
    # stima-api #7061 review: only the live policy with its own threshold writes the sessions.json readers act on
    live_run = live_config(args.config) and args.idle_minutes is None
    sdir = state_dir(cfg)
    sdir.mkdir(parents=True, exist_ok=True)
    cfg["_scan_cache"] = str(sdir / "transcript-scan-cache.json")  # what the transcript scan found, kept between runs
    # --bg-stop-only has a lock of its own: under the round's lock a pass started by resource-watch.sh would make the
    # scheduled round, minutes long and the only one that writes the report, skip itself. Both judge a worker again
    # right before its stop, so the worst overlap is a second `claude stop` that finds nothing to stop.
    lock = open(sdir / ("session-reaper-bg-stop.lock" if args.bg_stop_only else "session-reaper.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("session-reaper: another run holds the lock")
        return 0
    now = time.time()
    if args.bg_stop_only:
        # The full round owns the report, the "Close paths" rows, the shadow rounds and the transcript scan cache: this
        # pass only stops what that round would stop, with the same judgement and the same cap, and writes none of them.
        cfg.pop("_scan_cache", None)
        if cfg.get("BG_STOP", DEFAULTS["BG_STOP"]) == "off":
            print("bg stop only: BG_STOP is off")
            return 0
        found, _ = bg_stop_candidates(cfg, now)
        got, stopped = stop_bg(cfg, now, apply and live_run, found)
        print("\n".join([*got, f"bg stop only: {len(found or ())} candidates, {stopped} stopped"]))
        return 0
    if args.dead_claims_only:
        na = None
        if cfg.get("NO_AGENT_RELEASE", DEFAULTS["NO_AGENT_RELEASE"]) != "off":
            na = no_agent_sessions(cfg, now)
        res = release_dead_claims(cfg, now, args.apply, noagent=na)
        print("\n".join([*dead_claim_lines(res), *res["notes"],
                         f"dead claims: {len(res['released'])} released, {len(res['would'])} would release, "
                         f"{len(res['deferred'])} deferred, {len(res['young'])} under the grace, {res['alive']} alive"]))
        return 0
    rows, failures, reaped, seen, stale, notes, rounds, gathered = [], [], 0, [], [], [], [], []
    dead_claims = None
    swept = state_on = False
    STATE_ROWS.clear()
    # #6477, 2026-10-29: RUN_BUDGET is checked between sessions, so a run blocked inside one call (pid 22262, 30 min
    # at load 187) still wrote no report. A hard deadline raises in the sweep, whose handler records it, and the
    # report is written; SIGUSR1 dumps the stack to the log to show where a run is blocked.
    faulthandler.register(signal.SIGUSR1)
    faulthandler.dump_traceback_later(max(1, int(RUN_BUDGET)))  # a run past its budget logs where it is, unasked

    def _deadline(*_):
        global RUN_BUDGET
        RUN_BUDGET = -1  # every later session is kept unjudged
        if IN_REAP:  # never interrupt a close half-way: the reap finishes, the loop then stops judging
            return
        raise TimeoutError(deadline_msg)
    deadline_msg = f"run passed RUN_BUDGET+300 ({RUN_BUDGET + 300:.0f} s); remaining sessions unjudged, nothing more reaped"
    signal.signal(signal.SIGALRM, _deadline)
    signal.alarm(max(1, int(RUN_BUDGET + 300)))
    try:
        if apply and not args.only:
            stale = recover_exiting(cfg, now)
    except Exception as e:
        failures.append(f"recover exiting: {type(e).__name__}: {e}")
    try:
        gathered = gather(cfg, now, include_bg=True)
        sessions = sorted([x for x in gathered if not x.get("unattached")], key=lambda x: judge_order(x, cfg))
        if not args.only:
            prefetch(sessions, cfg, now)
            if cfg.get("SESSION_STATE", "on") == "on":
                try:
                    notes += produce_state(cfg, gathered, now, sdir, live_run)
                    state_on = bool(STATE_ROWS)
                except Exception as e:  # no state: decide() keeps deciding as before #7061
                    failures.append(f"session state: {type(e).__name__}: {e}")
        for s in sessions:
            if args.only and s["tmux"] != args.only:
                continue
            if time.monotonic() - RUN_START > RUN_BUDGET:
                # `working`: not read, it cannot close this run whatever the oracle says; `unjudged:run-budget`: it
                # could have closed and the budget ran out first (stima-api#7904)
                why = ["unjudged:run-budget"] if can_close_now(s, cfg) else \
                    ["working:" + (f"status:{s['status']}" if s["status"] != "idle"
                                   else f"idle:{s['idle_min']:.0f}<{idle_threshold(s, cfg):g}min")]
                rows.append(report_line(s, why, "keep"))
                seen.append((s, why, "keep"))
                continue
            keep, outcome = [], "error"
            try:
                keep = decide(s, cfg)
                keep = confirm_close(s, cfg, keep)
                if s.get("done_grace_error"):
                    notes.append(f"{s['tmux']} ({s['sid']}): DONE_GRACE shadow: {s['done_grace_error']}")
                if s.get("oracle_not_mine_error"):
                    notes.append(f"{s['tmux']} ({s['sid']}): ORACLE_NOT_MINE shadow: {s['oracle_not_mine_error']}")
                if s.get("done_release_error"):
                    notes.append(f"{s['tmux']} ({s['sid']}): DONE_RELEASE: {s['done_release_error']}")
                outcome = "keep" if keep else ("reap" if apply else "would-reap")
                if keep:  # shadow only: the outcome label changes, nothing below acts on it
                    try:
                        sv = shadow_verdict(s, cfg, keep, now)
                        s["blocked"], s["would_close"] = sv["blocked"], sv["would_close"]
                        outcome = ("would-close" if sv["would_close"] or s.get("done_grace_shadow")
                                   or s.get("oracle_not_mine_shadow") or s.get("state_shadow")
                                   or s.get("done_release_shadow") else outcome)
                    except Exception as e:  # a report-only verdict must not fail the sweep
                        notes.append(f"{s['tmux']} ({s['sid']}): shadow verdict: {type(e).__name__}: {e}")
                if not keep and apply:
                    global IN_REAP
                    IN_REAP = True
                    try:
                        outcome, fails = reap(s, cfg, now)
                    finally:
                        IN_REAP = False
                    if s.get("record") and outcome != "skipped:close-unconfirmed":  # stays "exiting" for recovery
                        mark_record(s["record"], outcome)
                    reaped += outcome == "reaped"
                    failures += [f"{s['tmux']} ({s['sid']}): {f}" for f in fails]
                    if outcome == "reaped":
                        outcome = "reaped, verified" if not fails else "reaped, VERIFY FAILED"
            except Exception as e:  # one bad session must not cost the others their report
                failures.append(f"{s['tmux']} ({s['sid']}): {type(e).__name__}: {e}")
            rows.append(report_line(s, keep, outcome))
            seen.append((s, keep, outcome))
        swept = True
    except Exception as e:
        failures.append(f"sweep aborted: {type(e).__name__}: {e}")
    mem, mem_acted, mem_alerts = [], 0, []
    try:
        if not args.only:
            mem, mem_acted, got, mem_alerts = mem_recycle_round(cfg, now, seen, gathered, apply, live_run)
            notes += got
    except Exception as e:  # a recycle that could not be judged leaves the sessions as they are; the type only, a message may name a flag
        notes.append(f"mem recycle: {type(e).__name__}")
    # stima-api#11279: the bare-tmux and background candidates are read (read-only) before the shadow counter, which
    # counts them, and listed in previews too; only the live policy's own run acts on them, further down.
    bare = bg = bg_alive = tmux_ids = None
    bare_closed = bg_stopped = 0
    bg_counts, bg_judged = {}, {}
    exiting_closed = sum("bare shell closed" in n for n in stale)
    if not args.only:
        try:
            if cfg.get("BARE_TMUX", DEFAULTS["BARE_TMUX"]) != "off":
                bare, tmux_ids = bare_tmux_sessions(cfg, now), read_tmux_ids()
                if bare is None or tmux_ids is None:  # either half unreadable: no candidates, no counted round
                    bare = tmux_ids = None
        except Exception as e:
            notes.append(f"bare tmux: {type(e).__name__}: {e}")
        try:
            if cfg.get("BG_STOP", DEFAULTS["BG_STOP"]) != "off":
                bg, bg_alive = bg_stop_candidates(cfg, now, judged=bg_judged)
        except Exception as e:
            notes.append(f"bg stop: {type(e).__name__}: {e}")
    try:
        if not args.only:  # one round per sweep; a path the sweep did not evaluate says so (evaluation_gaps)
            external = {"BARE_TMUX": (None if bare is None else {sid: name for name, sid, _ in bare}, tmux_ids),
                        "BG_STOP": (None if bg is None else {short: name for short, name, why in bg
                                                         if not why.startswith(BG_IDLE_PREFIX)},
                                    None if bg_alive is None else set(bg_alive)),
                        "BG_IDLE_WORKING": (None if bg is None else {short: name for short, name, why in bg
                                                                 if why.startswith(BG_IDLE_PREFIX)},
                                            None if bg_alive is None else set(bg_alive))}
            rounds = shadow_rounds(cfg, args.config, seen, sdir, now, args.idle_minutes is not None, external,
                                   evaluation_gaps(swept, state_on, seen))
    except Exception as e:  # the counter must not stop the report
        failures.append(f"shadow rounds: {type(e).__name__}: {e}")
    try:
        if not args.only:  # a one-session run would overwrite the list with that session alone
            idle_list(cfg, seen, now)
    except Exception as e:  # a report-only list must not stop the report
        failures.append(f"idle list: {type(e).__name__}: {e}")
    try:
        if apply:
            refused = []
            notes += [f"done marker written: {m}" for m in write_done_markers(cfg, gathered, now, refused)]
            notes += [f"done marker skipped: {m}" for m in refused]
    except Exception as e:  # a marker that could not be written only delays a reclaim
        notes.append(f"done marker: {type(e).__name__}: {e}")
    try:
        if not live_run:  # like sessions.json: only the live policy acts on GitHub; a preview or test config never does
            if cfg.get("DEAD_CLAIMS", "apply") != "off":
                notes.append("dead claims: skipped, not the live policy run (--dead-claims-only previews it)")
        elif not args.only and cfg.get("DEAD_CLAIMS", "apply") != "off":
            live_now = {s["tmux"] for s in gathered} | {s["name"] for s in gathered if s.get("name")}
            noagent = None  # stima-api#12322: the no-agent sessions, read (and their sightings recorded) by the live run
            if cfg.get("NO_AGENT_RELEASE", DEFAULTS["NO_AGENT_RELEASE"]) != "off":
                noagent = no_agent_sessions(cfg, now)
                if noagent is None:
                    notes.append("no-agent release: tmux or ps not readable; released nothing this round")
            dead_claims = release_dead_claims(cfg, now, apply, (live_now, {s["sid"] for s in gathered if s.get("sid")}),
                                              noagent=noagent)
            notes += dead_claims["notes"]
    except Exception as e:  # a claim left held is the state before this pass: never fail the sweep over it
        notes.append(f"dead claims: {type(e).__name__}: {e}")
    try:
        if not args.only and cfg.get("BARE_TMUX", DEFAULTS["BARE_TMUX"]) != "off":
            got = close_bare_tmux(cfg, now, apply and live_run, bare)
            bare_closed = sum(n.startswith("bare tmux: closed ") for n in got)
            notes += got
    except Exception as e:  # a shell left open is the state before this pass
        notes.append(f"bare tmux: {type(e).__name__}: {e}")
    try:
        if not args.only and cfg.get("BG_STOP", DEFAULTS["BG_STOP"]) != "off":
            got, bg_stopped = stop_bg(cfg, now, apply and live_run, bg, bg_counts)
            notes += got
    except Exception as e:  # a background session left running is the state before this pass
        notes.append(f"bg stop: {type(e).__name__}: {e}")
    if ORACLE_SKIPPED[0]:
        notes.append(f"oracle: {ORACLE_SKIPPED[0]} read(s) skipped past ORACLE_DEADLINE_SECONDS; those sessions kept")
    paths, alerts, due = {}, [], []
    try:
        if not args.only:
            paths = path_rows(cfg, apply and live_run, seen, bare, bare_closed, bg, bg_stopped, exiting_closed,
                              bg_counts.get("idle", 0), mem, mem_acted)
            unknown = {}
            alerts, due = round_alerts(cfg, paths, done_alive(seen, cfg, now, unknown), sdir, now, live_run, unknown)
            alerts = alerts + mem_alerts
    except Exception as e:  # an alert that could not be judged is reported, never a reason to drop the report
        failures.append(f"alerts: {type(e).__name__}: {e}")
    try:
        if not args.only and swept and STATE_WRITTEN:  # a sweep that aborted listed only some sessions: no list at all
            write_done_held(done_held_rows(seen, cfg, now))
    except Exception as e:  # a list that could not be written is absent, which readers read as unknown
        failures.append(f"done_held: {type(e).__name__}: {e}")
    signal.alarm(0)
    faulthandler.cancel_dump_traceback_later()
    mode = "apply" if apply else "report-only"
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now))
    report = [f"# session-reaper {mode} {stamp}", "",
              f"idle threshold {cfg['IDLE_MINUTES']} min; protected: {cfg['PROTECT'] or '(none)'}", "",
              "| tmux | session | status idle | issues | outcome | keeps it | held only by background shells "
              "| kept only by new gates | verification target |",
              "|---|---|---|---|---|---|---|---|---|", *rows,
              *[unjudged_line(label, why, bg_judged) for label, why, is_live in SKIPPED if is_live]]

    def idle_of(label):
        m = (SKIPPED_INFO.get(label) or {}).get("idle_min")
        return "?" if m is None else f"{m:.0f}"
    live = [f"- {label}: {skipped_why(label, why, bg_judged)} (unjudged, idle {idle_of(label)}m)"
            for label, why, is_live in SKIPPED if is_live]
    dead = sum(1 for _, _, is_live in SKIPPED if not is_live)
    report += ["", "## Skipped live sessions (not judged)", *(live or ["none"]),
               f"({dead} session files with no live process not listed)"]
    if paths:  # stima-api#11284: every path says whether it acts; a shadow path never reads as closing anything
        report += ["", "## Close paths (mode; candidates this round; acted)", *path_lines(paths)]
    if alerts:
        report += ["", "## Alerts", *[f"- {a}" for a in alerts]]
    if STATE_ROWS:
        report += ["", "## Session state (session_state.py, stima-api #7061)", "", *state_table()]
    if rounds:
        report += ["", "## Shadow rounds (" + ", ".join(SHADOW_SOURCES) + ")", *rounds]
    if dead_claims and dead_claim_lines(dead_claims):
        report += ["", "## Dead claims (stima-api#7527)", *[f"- {l}" for l in dead_claim_lines(dead_claims)]]
    if notes:
        report += ["", "## Shadow notes", *[f"- {n}" for n in notes]]
    if stale:
        report += ["", "## Stale exiting records", *[f"- {f}" for f in stale]]
    if failures:
        report += ["", "## Verification failures", *[f"- {f}" for f in failures]]
    out = Path(os.path.expanduser(cfg["REPORT"]))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(report) + "\n")
    print(f"session-reaper {mode}: {len(rows)} sessions, {reaped} reaped, "
          f"{len(failures)} verification failures; report {out}")
    if paths:
        print("session-reaper paths: " + "; ".join(f"{p}={m} {c} candidates {a} acted" for p, (m, c, a) in paths.items()))
    # stima-api#12322: the report is overwritten each round, so the no-agent lines also go to the log, with the round's
    # time, where a run of shadow rounds can be counted before NO_AGENT_RELEASE moves to apply.
    for n in notes:
        if n.startswith("no-agent release"):
            print(f"session-reaper {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))} {n}")
    for a in alerts:
        print(f"session-reaper ALERT: {a}")
    if due:
        if live_run:
            alert(cfg, due, "session-reaper: sessions are not being closed:")
        else:
            print("session-reaper: would alert (not the live policy run): " + "; ".join(due))
    if mem_alerts and live_run:  # an unconfirmed restart is not "sessions are not being closed": its own title
        alert(cfg, mem_alerts, "session-reaper: memory recycle:")
    if failures:
        alert(cfg, failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
