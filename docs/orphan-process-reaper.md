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
above and before the keep line, and `CC_DJ_PROC_AGE_BOUND` (`off`, `shadow`, `apply`; default `apply`) decides what
a past-bound tree with nothing to show it is used gets. It is separate from `CC_DJ_ORPHAN_PROC_REAP`, which keeps
its meaning for every verdict above; a `report` pass never stops anything, whatever the age bound says.

| Class | Applies to | Bound | Kept while | Past it |
|---|---|---|---|---|
| `workflow-step` | a ppid-1 tree kept as `owner-live` with positive Actions evidence: `GITHUB_RUN_ID`, or `GITHUB_ACTIONS=true`, in the environment part of the `ps eww` line (after the command) of its root or a member, or a working directory under a runner's work directory (`ci-runner-macos.../_work/`). Script text (`$GITHUB_*`, `::error`, a `GITHUB_RUN_ID=` in the command itself) or a path that merely contains `/_work/` is no evidence: such a tree is `owner-live-idle` | 360 minutes (above the largest `timeout-minutes`, 300) | a live lease; `gh run view <id> --json status -R <repo>` says the run is `in_progress` (or queued, waiting, requested, pending) | `WOULD-REAP(workflow-step ...)`; a step with no run id, its environment readable, has no run that can be live, and is kept while its owner's transcript was written within 24 h (`owner-transcript-Nh run=none`) |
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
  written through a temp file named for the pid and a rename. The listing is `ps -S -axo pid=,uid=,time=`; `man ps`
  says `-S` sums exited children into their parent, but on this host a child's CPU time did not show in its waiting
  bash (0:00.00 either way), so work done in short-lived children is not proven by it. CPU is compared per process
  (pid and start time): a member missing from the listing is `probe-failed:cpu`; a tree whose members differ from the
  baseline's (a child exited or started) is kept as `cpu-members-changed`, never read as idle; only a tree with the
  same members is summed per process and compared with 10 s. A baseline is accepted only when the samples from it to
  now are never more than 6 h apart (`cpu-sample-gap` otherwise, a keep): a forward clock jump, or passes that did not
  run, cannot turn a recent sample into a day-old one. A file over 16 MB, not JSON, of another version, or holding a
  number no float holds is no file: read as empty and rewritten.
- Who owns a tree, by name: an owner session's name is **established** when (i) the live registry
  `~/.claude/sessions/*.json`, the job record `~/.claude/jobs/<first 8>/state.json` or the name map
  `session-names.json` in the state directory has a row for its id (a row with an empty name establishes an unnamed,
  unprotected session), or (ii) its transcript `~/.claude/projects/*/<id>.jsonl` was read to its end within the cap
  below (its titles, or the absence of any, are then established). Nothing else establishes it: a lost, corrupt or
  over-cap map establishes nothing, and neither does a transcript that is missing, unreadable or cut by the cap.
- Leo's standing prohibition (stima-api#12289): a tree, or a stale wait-loop shell, whose owner session is named
  `AnyFast`, `anyfast-pricing`, `infra` or `relay-sop-N` (case-insensitive, stripped, the whole name) is written
  `LIST(protected: #12289 session=NAME age=Nh) pid=...` and never stopped, in every mode including `off`, and this
  covers the older verdicts too. Both names of a session count: its Claude Code name and its tmux session name (the
  registry's `tmux` field, `AnyFast:@23.%23`, up to the colon). The sources, in order: the live registry, the job
  record, the name map; a member whose readable environment carries `TMUX_PANE` that a live registry row's tmux field
  names (`%23` above) brings in that row's names too, so a `/clear` no pass saw is still covered (when two live rows
  name the same pane, either row's protected name protects); and last, only for an id none of the earlier sources has
  a row for and only for a tree about to be stopped, its transcript, read whole as a stream (1 MB chunks, a line over
  64 KB skipped, never loaded into memory), every `custom-title` (what `/rename` writes) and `agent-name` record:
  any record ever carrying a protected name protects, and the read stops at the first one. The transcript reads of
  one pass share one 60 s wall-clock cap; a read the cap ends establishes nothing. A name is printed and logged with
  control characters and line separators removed, and matched after that.
- The name map: every pass, in every mode including `off`, writes `{session id: {name, tmux, last_seen}}` from the
  registry and the job records, merged with what the file holds, so an id keeps its names after it leaves the
  registry: after a `/clear` (the registry record of the same pid moves to a new id, the tree still carries the old
  one) and after the session ended. A protected name is never replaced by one that is not. An entry not seen for 90
  days is dropped. The file is read again just before it is written, and merged, so two overlapping passes keep each
  other's ids; it is written through a temp file named for the pid and a rename. A file over 8 MB, not JSON, not the
  map's own shape, or holding a number no float holds is read as empty and rewritten.
- An owner whose name is not established: every verdict that would stop a tree (the dead owner and the stale wait
  loop above, and the age-bound classes) writes `LIST(owner-name-unknown: <verdict or class> sessions=<first 8>)
  pid=...` instead, in every mode, since a protected session cannot be ruled out. The summary line then ends
  ` owner-name-unknown=N` (printed only when N is not 0, so a pass with none reads as before).
- `ps eww`, which gives the environment, must show at least one process's environment; a view with none is a failed
  probe and the pass ends without a decision (`stopped early`). The session ids are read from the whole line; the
  Actions keys and `TMUX_PANE` only from the environment part after the command.
- `shell/dev-server-reaper.py` applies the same check through the same helpers (`SessionNames`, `env_scan` and
  `env_failed`, defined there and imported here): a tree it would stop is listed `LIST(protected: ...)` when a
  protected session owns it (a session id in a member's environment, the scratchpad of its root, or a member's pane),
  `LIST(owner-name-unknown: sessions=...)` when an owner's name is not established, or `LIST(owner-name-unknown: no
  session id and no member's environment readable)`; a `ps eww` view with no environment keeps every tree it would
  stop (`KEEP ... the session ids could not be read`). Its summary always ends ` owner-name-unknown=N`.
- What remains: a protected session's tree can still be stopped only when the owner id is in neither the registry, a
  job record, nor the map (the map row was lost, corrupt, over its cap, or past 90 days), its transcript was read to
  the end and holds no `custom-title` or `agent-name` record with the protected name (the name was never written to
  it), and no member carries the `TMUX_PANE` of a live registry row with that name; and, in the dev-server reaper
  only, a tree none of whose members carries a session id or sits in a scratchpad, with at least one member's
  environment readable, which is treated as nobody's session and judged as before. Pinned by
  `tests/orphan-process-reaper.sh` sections 12h and 13 and `ProtectedSessionTest`/`NameMapTest` in
  `tests/dev-server-reaper.py`.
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

Rollout (SCRIPT-SAFE-RULE): shipped in `shadow`; after five clean scheduled passes, every `WOULD-REAP` checked against
its signals (stima-api#12429), `apply` is the default and `config/disk-janitor.conf` carries
`: "${CC_DJ_PROC_AGE_BOUND:=apply}"`. Rollback is `CC_DJ_PROC_AGE_BOUND=shadow` or `off` in that file, which takes
effect on the next pass.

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
LIST(owner-name-unknown: class=owner-live-idle ... sessions=1a2b3c4d) pid=...      # any stop verdict, owner's name not established
orphan processes: stopped=0/25 kept=19 owner-name-unknown=1 (report only)         # the summary, when one was listed so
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
