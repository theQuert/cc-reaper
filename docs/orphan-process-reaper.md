# Orphan process reaper

`shell/orphan-process-reaper.py`, run hourly by `disk-janitor.sh --check` beside the dev-server reaper
(stima-api#9007). It stops two things, and since stima-api#12429 a third in shadow: a live tree past its age bound (below).

Why it exists: on 2026-11-18 the Mac mini ran at 0% CPU with a 5-minute load of 98 to 127. A read-only
inventory found dev servers, proxies and `until` shells whose Claude Code session was dead, and 23 Bash-tool
shells of one live session stuck in wait loops (two with no `sleep`, 22 hours and 2 days old). No existing
reaper could reach them: the monitor matches `claude ... stream-json`, `dev-server-reaper.py` judges launchers
by argv[0] inside a linked worktree, `session-reaper.py` closes tmux panes and skips `kind:bg`.

## What it stops

1. **A process tree reparented to launchd whose owning session is dead.**
   - Owner, in this order: `CLAUDE_CODE_SESSION_ID` in the environment of the root (one
     `ps eww -axo pid=,command=` for the host; only that one key is kept, no environment value is printed or
     logged; a root with an id is judged by every id in its tree, a root without one never takes its owner
     from a child, though a live id anywhere in the tree keeps it), then a `/tmp/claude-<uid>/<project>/<session id>/` path in the root's command line or working
     directory, then the `claude-task-worktree` marker of the root's linked worktree (its creator). Only a
     root shaped like a Claude-started tree (runtime or shell, the local stack's binary, a scratchpad path) is
     judged: a shared daemon carrying one session's helper is not that session's tree. Whoever the owner is
     found to be, a live claim on the root's linked worktree (`worktree-janitor.sh --claims`) keeps the tree,
     because a session's id can change while it lives (`/clear`). A claim probe that times out (120 s) reads as
     claimed; a working directory that cannot be read keeps the tree (`KEEP(probe-failed)`).
   - Dead means all of: no live pid in `~/.claude/sessions/*.json`; no live `pid` or `replPid` in the
     daemon roster `~/.claude/daemon/roster.json` (a hosted session is live while either is); not in the
     fresh session state file; the host has a record of the id (a transcript under `~/.claude/projects` or a
     job directory) and its transcript was not written in the last hour.
   - Several owners in one tree: it goes only when every one is dead.
   - Unknown owner, an id the host has no record of, an unreadable registry, roster or probe: kept, logged
     `KEEP(unknown-owner)` (or the probe's own reason). An unreadable registry or roster ends the run without
     a decision.
2. **A live session's own Bash-tool shell that waits.** The command contains
   `shell-snapshots/snapshot-zsh-`, its parent is that session's claude process, and it is an
   `until`/`while` ... `done` loop older than `CC_DJ_ORPHAN_PROC_LOOP_HOURS` (24); or the loop body runs
   nothing (`do :; done`, `do true`) and it is older than `CC_DJ_ORPHAN_PROC_SPIN_MINUTES` (10). The 24 hour
   bound sits above any background wait the standing rule allows (it exits on an event) and above `gh run watch`; the first Mac mini report run (2026-11-19) listed 22
   such shells of one session, 25 to 37 hours old, every one an `until grep ... ; do sleep N; done` on a file or
   process that never appeared. A shell with a descendant older than 10 minutes other than `sleep` or `tail`, spin-shaped or not
(or one whose start time cannot be read), has already ended its loop and the shell runs something: `KEEP(long-child)`. A
tool shell holding a live lease or listening with a connection is kept like a tree of rule 1 (`KEEP(lease)`,
`KEEP(serving)`), spin loops included.

## Age bound (stima-api#12429)

Every rule above keeps a tree that something owns or uses, and none of them had an age. On 2026-12-08 a
workflow step (`bash -c`, pid 18988) was 14 days 17 hours old and a `wrangler pages dev` tree (pid 62879) 15 days,
both kept as `owner-live` and `serving`. The age bound reads those two keeps against an age, after every protection
above and before the keep line, and `CC_DJ_PROC_AGE_BOUND` (`off`, `shadow`, `apply`; default `shadow`) decides what
a past-bound tree with nothing to show it is used gets. It is separate from `CC_DJ_ORPHAN_PROC_REAP`, which keeps
its meaning for every verdict above; a `report` pass never stops anything, whatever the age bound says.

| Class | Applies to | Bound | Kept while | Past it |
|---|---|---|---|---|
| `workflow-step` | a ppid-1 tree kept as `owner-live` with positive Actions evidence: `GITHUB_RUN_ID` or `GITHUB_ACTIONS` in the readable environment of its root or a member, or a working directory under a runner's work directory (`ci-runner-macos.../_work/`). Script text (`$GITHUB_*`, `::error`) or a path that merely contains `/_work/` is no evidence: such a tree is `owner-live-idle` | 360 minutes (above the largest `timeout-minutes`, 300) | a live lease; `gh run view <id> --json status -R <repo>` says the run is `in_progress` (or queued, waiting, requested, pending) | `WOULD-REAP(workflow-step ...)`; a step with no run id, its environment readable, has no run that can be live |
| `dev-server-idle` | a tree kept as `serving` | 72 h | a live lease; an ESTABLISHED connection to a port the tree listens on from outside the tree (loopback between its own processes does not count, nor does a node talking to its own workerd), or the owner's transcript or the worktree it runs in touched within 24 h | `WOULD-REAP(dev-server-idle ...)` |
| `owner-live-idle` | any other tree kept as `owner-live` | 72 h | a live lease (`with_local_resource.py`, or any unowned `--detach --ttl` lease); the owner's transcript written within 24 h; for a tree that listens, a client outside the tree connected now (as for `dev-server-idle`); or the tree's CPU time up by 10 s or more since the pass about 24 h earlier | `WOULD-REAP(owner-live-idle ...)` |
| `unclassified-old` | a ppid-1 process of this user that none of the above covers (not a launchd job, not a system path, not a protected family) | 72 h | none | `LIST(unclassified-old age=Nh cmd='...') pid=N`, counted, never stopped by this rule |

- Shadow: a would-reap tree is kept, and its line reads `WOULD-REAP(<class> age=Nh bound=Nh signal=none ...)
  pid=... owner=... cmd='...'`. A tree past its bound that something keeps is `KEEP(owner-live) pid=... age-bound: class=...
  age=Nh bound=Nh signal=<what keeps it>`; a tree inside its bound prints exactly what it printed before.
- Apply: the same trees are stopped like the rest (SIGTERM to the tree, children first, never SIGKILL) after the same
  recheck, and the verdict is read once more right before the signal, leases, listeners and connections read again;
  a signal that appeared keeps the tree (`KEEP(age-bound: a signal appeared: <signal> at the recheck)`), and so does a
  probe that fails there (`KEEP(age-bound: probe-failed:listening at the recheck)`). The log line is
  `STOPPED ... (age-bound <class> age=Nh bound=Nh signal=none ...)`.
- A signal that cannot be read keeps the tree and says so: `signal=probe-failed:<which>` (the run status, the
  environment of the step, the listener and connection listings, the transcript, the CPU listing, the working directory, the worktree). It never reads as idle. The CPU rule has a
  `cpu-baseline-pending` state until a sample from 23 to 48 hours earlier exists; the samples are kept in
  `~/.cc-reaper/state/age-bound-cpu.json` (`CC_DJ_PROC_AGE_BOUND_STATE_DIR` moves the directory), for owner-live trees older than 48 h,
  written through a temp file named for the pid. A tree's CPU time is the sum over the members present in both
  process listings (a child that exited in between does not void the sample; a root that is gone does). A sample that is
  not two finite numbers, or is dated after now, is no sample.
- Leo's standing prohibition (stima-api#12289): a tree, or a stale wait-loop shell, whose owner session is named
  `AnyFast`, `anyfast-pricing`, `infra` or `relay-sop-N` (case-insensitive, stripped, the whole name) is written
  `LIST(protected: #12289 session=NAME age=Nh) pid=...` and never stopped, in every mode including `off`, and this
  covers the older verdicts too. Both names of a session count: its Claude Code name and its tmux session name (the
  registry's `tmux` field, `AnyFast:@23.%23`, up to the colon). They are read, in this order, from the live registry
  `~/.claude/sessions/*.json`, the job record `~/.claude/jobs/<first 8>/state.json`, and the name map
  `session-names.json` in the state directory; only for an id none of those names, the last `custom-title` record
  (what `/rename` writes) within the final 2 MB of its transcript `~/.claude/projects/*/<id>.jsonl`.
- The name map: every pass, in every mode including `off`, writes `{session id: {name, tmux, last_seen}}` from the
  registry and the job records, merged with what the file holds, so an id keeps its names after it leaves the
  registry: after a `/clear` (the registry record of the same pid moves to a new id, the tree still carries the old
  one) and after the session ended. An entry not seen for 90 days is dropped. It is written through a temp file named
  for the pid and a rename; a file that cannot be read, or is not the map's own shape, is read as empty and rewritten.
  The map only knows what a pass saw: a name given and cleared between two passes, with no title in the transcript,
  is not known.
- An owner no source can name: a tree the age bound would select (`workflow-step`, `dev-server-idle`,
  `owner-live-idle`) is written `LIST(owner-name-unknown: class=... sessions=<first 8>) pid=...` and never stopped,
  in every mode, since a protected session cannot be ruled out. The verdicts that existed before the age bound (a
  dead owner, a stale wait loop) keep their behaviour for such an id: they stop it as before. That is a limit of
  the prohibition for an id whose name nothing on the host records.
- `shell/dev-server-reaper.py` applies the same check through the same helper (`SessionNames`, defined there and
  imported here): a tree it would stop whose owner (a session id in a member's environment, or the scratchpad of its
  root) is a protected session is written `LIST(protected: #12289 session=NAME age=Nh)`, in report and apply.
- Each pass ends with one line, `age-bound: would=N stopped=N unclassified=N kept-past-bound=N oldest=Nh`: `would`
  counts the trees the rules selected (stopped or not), `kept-past-bound` the trees past their bound that a live
  signal keeps (a run in progress, a lease, an outside connection, a transcript, a worktree, CPU growth; not a failed
  probe, a pending CPU baseline, a protected name or an unknown one), `oldest` is the age of the oldest tree past its
  bound whatever kept it, and nothing is printed in `off`.
- The knob is compared after strip and lower-case, and any value other than `off` or `apply` is `shadow`, in
  `disk-janitor.sh` and in the reaper alike: a misspelt value never skips the older verdicts. One line names a value
  not written as one of the three (`age-bound mode: CC_DJ_PROC_AGE_BOUND='Shadow' read as shadow`).
- The listing it adds to the pass is `ps -axo pid=,uid=,time=` and `lsof -nP -iTCP -sTCP:ESTABLISHED -Fpn`
  (`dev-server-reaper.py` `connections()` and `outside_client()`), and the status of a workflow run, one `gh run view`
  per run, only for a step past its bound.

Rollout (SCRIPT-SAFE-RULE): ships in `shadow`; after five clean scheduled passes, every `WOULD-REAP` checked against
its signals, one pull request sets `CC_DJ_PROC_AGE_BOUND=apply` in the host's `disk-janitor.conf`. Rollback is
`CC_DJ_PROC_AGE_BOUND=shadow` or `off`, which takes effect on the next pass.

## What it never stops

Kept even when the owner cannot be resolved: the tmux server; any process `launchctl list` names, whatever
its label (the `ci-runner-macos` and `gce-jit-broker` families, `run-loop.sh`, `Runner.Listener`, Chrome); docker and OrbStack; a `claude daemon`, `bg-pty-host` or `bg-spare`; a pid the
registry or roster lists as live; any claude or codex process in the tree; a tree whose pid owns a live
`with_local_resource.py` lease (its `owner_pid` alive, not past its `ttl`), and every tree of rule 1 while
any live lease names no owner pid (a `--detach --ttl` lease deliberately has none, and its resource lives in
another tree; conservative on purpose); a tree that listens on a port something
is connected to (`KEEP(serving)`); a never-kill pid (`CC_NEVER_KILL_PIDS`) and its descendants; the
reaper's own process tree.

## Stopping

SIGTERM to every process of the tree, children first, each only while its start time still matches the scan
(right before the signal the tree is read again: the root must be unchanged and no protected process may have joined it); `grace` seconds (10) later it
lists the survivors as `SURVIVOR pid=...`. There is no SIGKILL: a survivor is for a person, or a later
version.

## Switch and log

`CC_DJ_ORPHAN_PROC_REAP=off|report|apply` (default `report`) in `config/disk-janitor.conf`, with the two age
bounds `CC_DJ_ORPHAN_PROC_LOOP_HOURS` and `CC_DJ_ORPHAN_PROC_SPIN_MINUTES`. Each decision is one line in
`~/.cc-reaper/logs/disk-janitor.log`, prefixed `orphan processes:`:

```
CANDIDATE pid=48381 owner=147badd3 cmd='...' (its session ended; 1 processes)    # report
STOPPED   pid=... owner=... cmd='...' (...)                                        # apply
KEEP(owner-live|owner-recent|owner-claimed|unknown-owner|lease|serving|protected: ...) pid=...
SURVIVOR  pid=... (still running 10s after SIGTERM; not killed)
orphan processes: stopped=0/25 kept=18 (report only)                               # one summary per run
WOULD-REAP(dev-server-idle age=369h bound=72h signal=none) pid=... owner=... cmd='npm'   # age bound, shadow
LIST(unclassified-old age=103h cmd='cat') pid=...                                  # age bound, listed only
LIST(protected: #12289 session=AnyFast age=80h) pid=...                          # every mode, never stopped
LIST(owner-name-unknown: class=owner-live-idle ... sessions=1a2b3c4d) pid=...      # age bound, nothing names the owner
age-bound: would=1 stopped=0 unclassified=12 kept-past-bound=3 oldest=369h         # one per run, not in off
```

A process is logged as the basename of argv[0] only; a tool shell also gets its first 80 characters after
`eval '`, with credentials masked first: `--token X`, any `NAME_KEY=X`/`TOKEN`/`SECRET`/`PASSWORD` variable,
a `x-api-key: X` header, `Bearer X`, `Basic X`, the password of `curl -u user:pw` and of a `://user:pw@` URL. The
session id is logged as its first 8 characters. A failure of the reaper is logged and never fails the janitor. The janitor runs it unbuffered with a 600 s
bound; a non-zero exit, 124 for the bound, is logged as `orphan processes: stopped early (rc=N)` after the
lines it had printed.

Rollout (SCRIPT-SAFE-RULE): ships in `report`; after five clean scheduled runs, spot-checked against the
process table, the host's `disk-janitor.conf` sets `apply`. Rollback is `CC_DJ_ORPHAN_PROC_REAP=off`.

Tests: `tests/orphan-process-reaper.sh` (fixture `ps`, `lsof`, `launchctl`, `gh` on PATH, a recording `kill`, a
sandbox HOME) and the `--check` contract in `tests/disk-janitor.sh`.
