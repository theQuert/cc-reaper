# Changelog

## [Unreleased]

### Added
- **`resource-watch.sh`: each snapshot line says how many pages were swapped out since the last round (stima-api
  #14336).** `swapped_out=<pages>` follows `kzone_rate=`, from the Swapouts count the script already reads and
  keeps; `?` on the first round, when unreadable, or after a restart. Used swap is a stock that stays high after
  the paging stops (5 to 6 GiB all of 2026-12-22 with no swapouts in a 40-second read), so a reader that gates
  work on memory could not tell paging from old swap out of this log; nothing here decides or alerts on it.
- **`session-reaper.py`: the report lists the sessions at or above `MEM_REPORT_MIN_MB` (stima-api #14336).** A
  long-lived session grows (31 days: 3,763 MB, 2,539 MB of it compressed, which `ps` rss does not show). Each round's
  report now has a `Memory` section, largest first, read with `/usr/bin/footprint`, and the log one `session-reaper
  memory:` line; the default floor is 2048 MB and 0 turns it off. The list takes at most
  20 s of a round, never more than the round has left, and counts the sessions it did not read. It is a list only: the reaper never closes or
  restarts a session for its memory, and a person restarts one with `claude --resume <session id>`.

### Fixed
- **`disk-janitor.sh`, evidence rule: nothing is deleted on the day its issue closes (stima-api #14518).** The rule
  deleted a directory for good once every issue it named was closed and it had been quiet for a week; one such
  directory held the only copy of a tool that scripts elsewhere still ran. Now a directory that holds a compiled
  program stays, and so does every entry that a file under `CC_DJ_RET_EVIDENCE_REFS` names (the `KEEP` line gives its
  size and the reason). The rest, archived sessions and clean worktrees included, moves to
  `CC_DJ_RET_EVIDENCE_HOLD_DIR` (`~/.cc-reaper/held`) beside a list of its files and is deleted there after
  `CC_DJ_RET_EVIDENCE_HOLD_DAYS` (30). To put one back, `mv` it and name it in a reference file, or the next run moves
  it again; a linked worktree may come back as files only, so its list names the commit. A reference that is missing
  or cannot be read whole, or a holding area that cannot be used, keeps everything and says so in the log. The report
  line gains `held=<n>`; disk space comes back only when an entry leaves the holding area.
- **`cc-reaper-monitor.sh`: a process the monitor will not signal costs no process (stima-api #14336).** The scan
  ran seven `awk` and up to seven `grep` for every line of the process table and a `ps` plus a `grep` for every
  orphan group leader: about 17,000 process starts a run on a host with 592 processes and 350 leaders, every
  10 minutes, seen as 744 process starts a second system-wide. Both scans now skip, with shell builtins, each line
  that holds none of the words a selector pattern needs (`_CC_MON_SCAN_RE`, `_CC_MON_LEADER_RE`); a line that
  holds one goes through the unchanged selectors. `tests/monitor-scan-forks.sh`: the pids signalled over a table
  that walks every branch are the ones signalled before, 500 daemons cost 4 `awk`, `grep` and `ps` runs (8,003
  before), and every alternative of every selector pattern contains one of the words.
- **`session-reaper.py`: a stopped background session leaves its row in `closed-sessions.md` (stima-api #14027).**
  `claude stop` of a background session wrote nowhere but the rewritten-every-round report, so a stop could not be
  judged afterwards and had no resume line. Each stop now appends the name, the session id, the reason as judged
  at stop time and `claude --resume <id>`. The tests' `CLOSED_LOG` points at a temp file, so no test writes the
  real log.
- **`worktree-janitor.sh`: an error the per-transcript check did not expect is doubt (stima-api #13464).** The
  program caught `OSError` only; any other error left with status 1, which the caller reads as "the transcript
  does not name the tree", an answer a tree may be removed on. A record nested deeper than `json` can load
  (`RecursionError`) after a turn that named the tree was answered that way. Every unexpected error now answers
  2, so the tree is kept. A `python3` that was killed or crashed (status 137, 139) was passed through and read the
  same way; any status other than 0 or 1 is now 2.

### Changed
- **`worktree-janitor.sh`: the first tree of a session scan asks its transcripts in one process too
  (stima-api #13464).** Each session scan starts an empty projection cache, and only the per-transcript check
  wrote projections, so the first tree to reach the structured question asked every transcript the slow way:
  710 recent and 12 live transcripts, 65-80 s of `claims` on one tree in the full sweeps of 2026-12-20. The one
  pass now builds each projection that is simply missing with the per-transcript check's own program and then
  answers from the files as before. A changed transcript, a `.fatal` or `.unsafe` projection, a missing or
  duplicate transcript and an unknown harness still answer `?` and are asked the slow way.
- **`session-reaper.py`: `BG_IDLE_WORKING` is `apply` by default (stima-api #14027).** A `working` background
  session with no process under it, no turn in its transcript for `BG_IDLE_WORKING_MINUTES` and no wakeup or cron
  pending is stopped the way `BG_STOP` stops a finished one, while `BG_STOP` is `apply`. The shadow record before
  the change: a streak of 7 clean rounds over 3 sessions, 4 of them verified, and no miss after the install of the
  turn reading of #224 (2026-12-20T03:55Z). `BG_IDLE_WORKING=shadow` in the live config goes back.
  Before the promotion, two holes a review of it found are closed: a queued prompt made an idle-working candidate
  of any job whose transcript had stopped, before its state was read, so a `blocked` permission or question wait
  was stopped; now only a state the rule accepts without a queued prompt is, and a last turn that asks a person
  keeps the session (`waiting:asking`). And pending crons were creates minus every `CronDelete`, so deleting a
  one-shot that had already fired cancelled a live cron; a delete now cancels only the cron whose job id it names,
  and a cron whose id cannot be read stays pending (transcript scan cache v2).

### Fixed
- **`worktree-janitor.sh`: a sweep checks each harness transcript's claims once, not once per tree (stima-api #13464).**
  The structured tool-call question asked every live and recent transcript in turn for each candidate tree, and each
  ask took about eight processes even when the activity snapshot's projection was ready; on 2026-12-20 the hourly
  sweep spent 746-913 s of `claims` on about 30 candidate trees against 355-377 recent transcripts, about 7 s per
  tree in the foreground. One process now answers a whole list per tree from those projections (0 named, 1 not
  named), with the shell's own shard, identity and search; a transcript that changed, a `.fatal` or `.unsafe`
  projection, a missing or unreadable transcript, a path or shard named twice, an unknown harness, or a failed or
  malformed answer is asked one by one as before. The kept and removed sets are unchanged. Measured on the host:
  0.38 s per tree instead of 6.97 s. Tests: `tests/worktree-janitor-claims-once.sh`.
- **`session-reaper.py`: a harness notice is not a turn of a background session (stima-api #14027).** The
  idle-working rule (`BG_IDLE_WORKING`, still `shadow`) took the newest `timestamp` of any transcript row. On
  2026-12-20 at 02:18:39Z the harness wrote one `system` row ("Remote Control disconnected") to every session; two
  sessions idle for hours stopped being candidates, and the shadow record counted two misses and fell from 16 clean
  rounds to 0. `last_turn_at` now reads only `user` and `assistant` rows; a tail with none keeps the session
  (`unknown:transcript`). The `user` row a `/rename` typed into every pane leaves is not a turn either. A session
  whose subagent or workflow transcript was written inside the bound is kept (`working:subagent`): it runs inside
  the claude process, with no child and no turn of the session's own.
- **`session-reaper.py`: an idle background session with a wakeup or cron pending is kept (stima-api #14019).** A
  session that ended its turn on `ScheduleWakeup` or holds a cron has no child process and no turn while it waits,
  the shape the idle-working rule (`BG_IDLE_WORKING`, still `shadow`) names. The rule now reads the transcript's
  pending wakeup and crons for a session past the bound and keeps it (`working:wakeup-pending`,
  `working:cron-pending`); a scan that is cut or fails keeps it too (`unknown:scan-unread`, `unknown:transcript`).
- **`session-reaper.py`: a background session's idleness is measured from its last turn (stima-api #14014).** The
  idle-working rule (`BG_IDLE_WORKING`, still `shadow`) read the transcript file's modification time, and the harness
  appends rows with no `timestamp` (`mode`, `permission-mode`, `session-owner`) to an idle session, so the rule named
  no session in 138 shadow rounds. It now takes the newest `timestamp` in the last 1 MiB of the transcript; with no
  such row the session is kept (`unknown:transcript`). The reason reads `no transcript turn for N min`.

### Added
- **`session-reaper.py`: the report says why each background session is kept (stima-api #14014).** A `kind:bg` row
  and its line under "Skipped live sessions" read `kind:bg: kept, <reason>` or `kind:bg: stop candidate, <why>` when
  the round judged that session; `bg_stop_candidates(judged=…)` hands the answers back by session id.
- **`worktree-janitor.sh`: the `holders` step is split by what it waits on (stima-api #13464).** After each
  `<phase> phase steps:` line an apply run logs `<phase> phase holders: lsof=…s claims=…s inbound=…s launchd=…s`,
  which adds up to the steps line's `holders=`: `lsof` the machine-wide process scans and matching a tree against
  them, `claims` the harness session scans and the claim and lease questions read from transcripts, `inbound` the
  node_modules link scans, `launchd` the plist scans. A slow tree whose slowest step is holders gets
  `slow tree holders: <basename> lsof=N claims=N inbound=N launchd=N`. The steps and slow tree lines are unchanged,
  and nothing is asked at another time: measurement only. Tests: `tests/worktree-janitor-holder-scans.sh`.
- **`worktree-janitor.sh`: each apply phase logs where its seconds went (stima-api #13464).** One
  `<phase> phase steps: status=…s fetch=…s landed=…s holders=…s idle=…s size=…s abandon=…s recheck=…s action=…s other=…s trees=N elapsed=…s`
  line per phase, budget exhausted or not, and `slow tree: <basename> secs=N slowest=<step>:N` for a tree at or over
  `CC_WJ_SLOW_TREE_SECS` (default 60). Read from bash's `SECONDS`, no fork per step; nothing else changes.
- **`worktree-janitor.sh`: `abandon-archive`, an exit for `KEEP(unlanded)` and `KEEP(unrebuildable=N)` trees nobody touched (stima-api #12756).**
  On 2026-12-10 the Mac mini held 110 worktrees (69 GB) and a sweep kept 105 of them, 46 `codex/*` branches among them,
  because neither keep reason had an expiry. A tree with no holder, no live session, no commit, file or git
  `HEAD`/`index` newer than `CC_WJ_ABANDON_DAYS` (default 7), no launchd job, inbound link or operation in progress, and not
  deny-listed is archived to `~/.cc-reaper/archive/<repo>/<tree>-<UTC>.<random>/` (commit bundle, tracked diff, untracked and
  ignored tars, read back before anything is removed) and then reclaimed; the branch stays. A failed archive keeps the tree.
  On probation: by default it only logs `WOULD-ARCHIVE-RECLAIM <path> reason=... idle_days=... archive_bytes=...`; name
  `abandon-archive` in `CC_WJ_PROMOTED_RULES` to let it decide. Not asked: open GitHub issue claims (network per tree). Asked once per UTC day, not
  at every hourly sweep: `<state dir>/abandon-pass` is written only when a pass ran to its end. Tests:
  `tests/worktree-janitor-abandon-archive.sh`.

### Fixed
- **`worktree-janitor.sh`: a wip send that failed is named and remembered, so the next sweep does not pay for it again (stima-api #13464).**
  On the live host four trees of one repository failed `_cc_wj_wip_send` every hourly sweep, each after 98 to 214 s in the
  pre-removal `holders` step, and the sweep ran out of its budget with 33 trees unexamined; the send discarded every error.
  Now the kept line and the log carry `WIP-SEND-FAILED <worktree>: <why>` (`ref-format`, `head`, `tree`, `commit`,
  `push: timeout` or `push: refused: <git's first line, URLs and tokens removed, 160 characters>`, `read-back`, `changed`),
  and the failure is recorded (path, HEAD, epoch, why; one row per tree, `<state dir>/wip-send-failed.tsv`). A tree with a
  record for its current HEAD younger than `CC_WJ_WIP_RETRY_HOURS` (default 24; 0 turns it off) is not a wip candidate: it keeps as
  the dirty tree it is, prints `wip send failed N h ago (<why>); retried after M h or a new commit`, and skips the recheck. An
  unreadable or malformed record file is no record (the send is tried). Such a tree is also not offered to `abandon-archive` (shadow or auto): it only skips the send, so it can never be removed or archived by this change; a record epoch that is not a canonical positive decimal is no record.
  Tests: `tests/worktree-janitor-wip-retry.sh`.
- **`wip-backup.sh`: a vanished worktree or file during the snapshot counted as a failure (stima-api #6207).**
  The race between `ls-files` and `add` made a run log `add failed` / `FAIL snapshot` and exit 1 (seen 2026-11-20 and
  2026-11-24). A checkout that is gone when the snapshot fails is now skipped with a `skip` line; a vanished file gets
  one more snapshot, and only a second failure in a checkout that still exists is a FAIL.
- **`host-temp-reaper.py`: the `aged` kind left leak directories whose tail has no digit (stima-api #7106).** One Python
  `mkdtemp` name in twelve has an all-lowercase tail, and a tail whose second character is `_` was read as six
  characters under a prefix nothing shares; a pass that ended `not reached=0` left about 2,400 directories idle past the
  7 days. A tail that does not look random is now a candidate when 20 entries of the pass share its prefix and have such
  a tail of the same length themselves, counted apart from the random-looking ones; the eight character tail is read
  before the six; a tail of digits only is never a candidate. Under a prefix with such a crowd, a directory named with
  a word of that length (`restart-backup` beside twenty `restart-wycuml`) goes too once it is idle 7 days with no
  holder. The 7 day bound and the holder checks are unchanged.

### Changed
- **`worktree-janitor.sh`: an apply run keeps a tree that is not idle before its status and holder reads (stima-api #13464).**
  On 2026-12-18 `status` (143-386 s) and `holders` (119-877 s) were most of every apply run and were paid for every
  tree, while 75 to 93 trees a run were kept. The removal phase of an apply run now asks first, after the deny list
  and the session's own checkout, whether the tree is idle at the shortest window any removal path asks
  (`KEEP(recent-activity)`, or `KEEP(idle-unknown)`, if not; an accepted task is not decided here). A report still
  reads every tree. The set removed is the same; some kept trees name an earlier reason. The steps line ends with
  `status_trees=N holders_trees=N`.
- **`session-reaper.py`: `ORACLE_NOT_MINE`, `STATE_DONE` and `DONE_RELEASE` are `apply` by default (stima-api#12453).**
  In shadow none of them ever closed a session: `ORACLE_NOT_MINE` and `DONE_RELEASE` are pull-request-only sources that
  clean rounds never promote, and `STATE_DONE`'s live counter showed streaks of 273 to 470 rounds that verified none. A
  conf line `<FLAG>=shadow` or `off` still wins. To stop the close of a done session whose only keep is its own check-by wait, set
  both `ORACLE_NOT_MINE=shadow` and `DONE_RELEASE=shadow`: DONE_RELEASE judges an open held card by the not-mine rule
  whatever ORACLE_NOT_MINE says. The Close paths row of `ORACLE_NOT_MINE` now counts its closes as
  acted. A reply that names `BLOCKED:#N` or asks the person a question (a line ending on `?`, the `question:` gate of
  `DONE_RELEASE`), and a session with no reply to read (empty, or no transcript), never has its claim ended as not-mine
  or released by `STATE_DONE`. Known limit: uncommitted or unpushed work is checked only in the worktrees a session owns
  (its marker or its cwd), never in a shared primary checkout it may have worked in.
- **`session-reaper.py`: background workers that sit idle are judged (stima-api#12453).** `BG_IDLE_WORKING_MINUTES` is
  60 (was 120); a job whose only work in flight is a queued prompt is kept while its transcript moves and is an
  `idle working` candidate past the bound (`loop #13287 new` sat 4135 min on `in-flight:queued`); the new
  `BG_IDLE_WORKING_NAMES` (default `mac-card *`) names jobs judged by `BG_IDLE_WORKING` alone, never stopped for done,
  failed or a usage-limit block. `BG_IDLE_WORKING` stays `shadow`.
- **`docs/host-memory.md`: the host is not restarted.** The "When to restart" section recommended a restart at wired
  12 GB or `kzone` 10 million; the founder ruled on 2026-11-20 that the Mac mini stays online, so the section now says
  what to do at that number instead (move work to InstaBox, stop the launch paths that grow the zone).

### Removed
- **`session-reaper.py` and `session_state.py` no longer read stall marks (stima-api #7904).** `stall-watch.py` was retired
  and nothing writes `STALL_MARK_DIR/<session id>.json`, so the `stalled:<fingerprint>` keep reason, `stall_mark()` and
  the `STALL_MARK_*` keys are gone; a leftover key in an installed conf is ignored.

### Fixed
- **`worktree-janitor.sh`: a session resumed from another session's transcript maps to that transcript instead of being
  `session-unknown` (stima-api #7026).** A background session started as `claude --resume <dir>/<other-uuid>.jsonl`
  (the release-owner session) records an id that has no `<id>.jsonl`, so it counted as unmapped and the fallback kept
  every tree with activity inside the session grace; with about 13 acceptance trees made a day the window never emptied
  (51 landed clean trees held). When the id has no transcript at all, the janitor now reads the `--resume <v>`,
  `--resume=<v>` or `-r <v>` value (an absolute `<uuid>.jsonl` path or a bare uuid) off the session's own command line,
  once the pid is bound to the record by its id or its `procStart`, and maps the one transcript it names (re-reading the
  command line to prove the pid was not reused). The session then keeps exactly the trees that transcript names, and the
  log says `resolved-by=resume-arg`. No `--resume` value, two different values, a value naming no transcript or a
  different directory, or an unbound pid stays `session-unknown` with the old fallback.
- **dev-server-reaper: a server whose session ended is stopped even when it is published, `next start`, or in a scratchpad (stima-api #8763).**
  On 2026-11-17 23 dev servers had run 4 to 35 days, and the log of the hourly `--check` showed why: 292 of 352
  verdicts were "published by tailscale serve", 44 "no hot-reload socket to judge use by", and a `node proxy.mjs` or a
  standalone `next start` under a dead session's `/tmp/claude-*/<id>/scratchpad` was never in a linked worktree or never a
  known launcher, so nothing ever stopped. A tree is now stopped when nothing is connected and its owner is proven
  ended, whatever `tailscale serve` says: no live or in-grace claim, and for a worktree nothing touched it for 3 days, and
  for a scratchpad session its transcript unwritten for 24h and held open by nobody. A missing claim alone is not proof
  (a session in the primary checkout can have started a server and moved on). The owner is read from the root's cwd or
  script only. A live or in-grace owner, a listening proxy of one that names the server's port, a connection, a review
  front, or an owner it cannot attribute still keeps it, and a grace-level owner's proxy is never idle-reaped.

### Added
- **host-temp-reaper: a prefix-named mkdtemp directory untouched for 7 days and held by nothing is reclaimed (stima-api #7106).**
  On 2026-11-20 `$TMPDIR` held 65,848 entries, 57,092 of them older than 7 days: `security-review-gate-XXXXXXXX`,
  `.tmpXXXXXX`, `restart-XXXXXX`, `neo-rot-…`, `stable-version-…` and a long tail of tests' own names, none of them in
  any list. The new `aged` kind takes the shape (`<prefix><-, . or _>` plus a random 6 or 8 character tail) instead of
  one more name, and only where a leak shows: at least 20 entries of the same pass share the prefix, the tail is not a
  word or a number, and the name is not reverse-DNS (`com.*`, `org.*`, ...). A directory only, under the per-user temp
  directory only, nothing under it changed (mtime or ctime) for 7 days, no socket inside it, no open file, cwd or
  command line reaches it, and `lsof +D` finds no holder. It shares `--tmpdir-budget-seconds` with `tmpdir`, oldest
  first; the run's summary gains `aged=x/y`. Every kind now also keeps a tree that holds a socket or whose ctime is
  recent, and the holder scan reads `T//x` as `x`.
- **worktree-janitor: evidence that has expired no longer keeps a landed idle tree (stima-api #7895).** After #7881 the
  installed janitor still kept 67 of 137 trees as unrebuildable, most for files under `.codex/evidence/` that the
  `archive:` line cannot copy (bigger than 1 MiB, or not a regular file). A landed, idle tree whose only unrebuildable
  entries are under `CC_WJ_EVIDENCE_EXPIRY_ROOT` is now removable when every issue its top-level entries name (the leading
  digits, in the GitHub repository of `origin`) is closed and the newest file is at least `CC_WJ_EVIDENCE_EXPIRY_DAYS`
  (default 7) old: the founder's rule of 2026-11-11, evidence goes after 7 days and only when its issue is closed.
  Anything unknown keeps the tree (a name with no number, a date-like name, a non-GitHub remote, a failed or
  timed-out `gh api` lookup, a credential-shaped file anywhere under the root, another unrebuildable entry). Issue states
  are asked once per run and issue. `CC_WJ_EVIDENCE_EXPIRY_MODE` ships `shadow`: nothing changes and
  `rule=evidence-expired action=would-remove` goes to the spot-check log; `apply` lets it decide, `off` disables it.
  The files the `archive:` line can copy are still copied and verified first.
- **worktree-janitor: a rule on probation can be promoted on its own (stima-api #7895).** `CC_WJ_PROMOTED_RULES`
  (whitespace-separated rule names) makes the named rules decide as under `CC_WJ_NEW_RULES_MODE=auto` while every other
  rule stays in spot-check. The shipped config promotes `primary-skills-link` and `session-unknown-per-tree`, whose
  spot-check records are clean, and keeps `dirty-pressure` (5 named trees hold commits origin does not contain),
  `pushed-idle` and `build-output` (no records) on probation. A run's report ends with one `rule-effect:` line per rule
  that freed, or in spot-check would free, something: trees and GiB.

### Fixed
- **worktree-janitor: a transcript a session moved no longer keeps every tree of the pass (stima-api #7881).** A Claude
  session that enters a worktree has its transcript moved to that worktree's project directory. The sweep lists
  transcripts once and spends minutes judging trees, so the listed path could be gone when a candidate asked, which
  read as "could not be parsed", one unknown record, and (in the default spot-check mode, which decides as `global`
  does) every clean landed idle tree of the pass kept: 4 of the 35 removal passes that examined trees on 2026-11-11, 3-4 trees each. The
  session id's transcript is now looked up where it went (only when it is found in exactly one place) and read there; a session whose last cwd is a tree claims it (scope `moved-cwd`).
  A transcript that is nowhere, unreadable or without a cwd is still an unknown record.

### Removed
- **cc-reaper no longer writes to Neo's inbox, reads relay requests or nudges sessions (stima-api #7079).** The Grok
  bot keeps three abilities: it reads the Eng board, talks progress with the founder and opens tmux sessions on the
  Mac mini. So the sinks and readers that served its dispatch role are gone: `session-reaper.py` drops the DONE
  header in `~/handoffs/neo-inbox.md` (`DONE_INBOX`, `DONE_INBOX_SHADOW`), the `handoff-pending:relay#N` keep reason
  and its `relay-requests/` read (`RELAY_DIR`, `RELAY_MAX_AGE_HOURS`), the idle-list inbox post
  (`IDLE_LIST_INBOX`), the ROUTE/DONE nudges to `ops-dispatch/events.log` (`NUDGE_EVENTS`, `NUDGE_STATE`) and the
  claim-less inbox DONE release (`NOCLAIM_DONE`): a claim-less session is now closed only by its own `SESSION-DONE:`
  line. `stall-watch.py` reports `STALL` and `PROMPT-STALL` as log lines (`~/.cc-reaper/logs/stall-watch.log`)
  instead of inbox blocks (`STALL_INBOX`); marks and the `STALL_PUSH` founder ping are unchanged.
  `gce-disk-watch.py` logs `GCE-DISK ALERT|STILL|RECOVERED` lines and notifies (`GDW_INBOX`, `GDW_EVENTS_LOG`,
  `GDW_REALERT_INBOX` removed; a stored `inbox` or `events` pending write is dropped, never sent).
  `resource-watch.sh` drops the disk pause chain (`CC_RW_PAUSE_EVENTS`, `CC_RW_EVENTS_LOG`, the `DISK-PAUSE` and
  `DISK-RESUME` events.log lines); the disk flags are still written. A left-over key in an installed conf is
  ignored. Kept: session reaping by its own evidence, the oracle gate, the never-kill classes, the worktree janitor,
  the disk watches and the `SESSION-DONE:` line.

### Added
- **`gce-disk-watch.py` reads the GCE CI hosts' root disk from the Mac mini and tells a full or unreadable one
  once (EL-T24, shadow by default).** stima-ci-ctl-1's `/` sat at 100% on 2026-10-30 with nothing alerting,
  since every disk alarm lived on that host or went through its gateway. Every 10 minutes
  (`com.cc-reaper.gce-disk-watch`, deployed by `install.sh` but never started unasked) it runs one IAP
  `df -P / ; df -Pi /` per host, bounded per host (90 s) and per run (240 s), and judges `disk-high`
  (used >= 90%, under 2 GiB free, inodes >= 90%, told on the first read) or `unreadable` (told after
  `GDW_UNREADABLE_ROUNDS`, 2, reads in a row; `no-ssh-key` without gcloud's key, which is then never called).
  A host in `GDW_KNOWN_UNREADABLE` (shipped: stima-ci-1 and stima-ci-deploy-1, whose OS Login refuses the
  Mac's key by design) is still read every round, but a failed read is logged `known-unreadable` and never told
  `unreadable`; a `disk-high` it last read stays and re-alerts until a read shows it clear. An existing
  ~/.cc-reaper/gce-disk-watch.conf is kept by install.sh: add the `GDW_KNOWN_UNREADABLE` line to it by hand.
  A damaged state entry reads back as `ok` and never stops a round. One notice per host per state change, a
  re-alert at most every 120 minutes, one recovery line. `GDW_APPLY=0` logs `would alert` lines only;
  `GDW_APPLY=1` writes an `## EL-T24-GCE-DISK <host>` inbox block, a `P0 GCE-DISK` events.log line and a
  notification, all local, retrying a failed channel alone. Policy: `config/gce-disk-watch.conf`, installed
  when absent. Tests: `tests/gce-disk-watch.py`, `tests/install-check.sh`.
- **`CC_NEVER_KILL_PIDS` (default `70987 4565`): pids no cc-reaper path signals, nor any process
  descended from one** (EL-T24-STORAGE-LOAD-REAPER). Honoured at the one signal boundary of each
  path that ends other processes: `_cc_reaper_kill_pid` (`claude-cleanup`, `claude-guard`,
  guard-runner), the orphan monitor's `terminate_unless_user_protected`, the Stop hook, and
  `dev-server-reaper.py` and `host-temp-reaper.py`. Each refusal logs `never-kill <pid>`; an
  unreadable process table protects every pid. Not covered here: `resource-watch.sh` (ends its own
  overrun reclaim's tree) and the timeouts that end a script's own child. Tests: `tests/never-kill.sh`,
  `tests/stop-cleanup-orphans.sh`, the two Python suites.
- **The guard LaunchAgent no longer signals a runaway MCP server a live session is using**
  (`CC_RUNAWAY_SPARE_IN_USE`, default 1, forced to 1 by `guard-runner.sh`). In use means a Claude or
  Codex CLI among its ancestors (a stdio server is its session's child) or connected, itself or
  through a process it started, to a TCP port the server listens on (claude-mem's worker, chroma in
  http mode). It is named in the guard's log instead; an lsof that cannot answer spares it. Only a
  hot server no session uses is still reaped. Test: `tests/guard-runaway.sh`.
- **The repository is the source of truth for every deployed agent, and `install.sh --check` sees
  them all.** The installer now deploys `session-reaper.py`, `stall-watch.py` and `wip-backup.sh`
  and schedules session-reaper, stall-watch and reclaim-byproducts (its plist, the one
  `--install-launchd 2h` writes, is now in `launchd/`); wip-backup stays opt-in, installed and
  compared only where its plist or `wip-backup.conf` exists. The resource-watch plist takes the
  deployed 180 s cadence and its two thresholds. `session-reaper.conf` is installed when absent and
  reported like the other policies. `--check` adds a `MODE` line for a deployed script that is not
  755, compares LaunchAgents as property lists, and counts `*.bak-*` hand-deploy backups. An update
  leaves an agent that is current and loaded alone. Test: `tests/install-check.sh`.
- **`session-reaper.py` judges the claim-less sessions it kept for good (EL-T24, shadow by default).** Sessions in
  the primary checkout with no worktree (dispatch, sec-p1, apertis-ops idle 283-419 min) had no claim, so only
  a `SESSION-DONE:` line could close them. Under `NOCLAIM_DONE=shadow` one whose newest neo-inbox header is DONE
  (older than `IDLE_MINUTES` and its newest prompt), with no child process, background shell, loop, schedule,
  dirty or unpushed worktree or cwd, and no oracle claim, is reported `would-close`; `apply` closes it through
  every existing gate. `claim-unknown` names its cause (`no-worktree`, `no-issue-branch`, `no-github-remote`);
  background and pane-missing sessions are `unjudged` rows with idle minutes; `CC_NEVER_KILL_PIDS` (default
  `70987 4565`) keeps a session whose pane tree holds one, re-checked before `/exit` and before a kill.
- **`resource-watch.sh` tells a pause or a resume of heavy work once, as an events.log line (shadow by
  default), and its snapshot line carries swap and rate (EL-T24).** After a round writes its flags, the
  combined pause state (any of `disk-emergency`, `disk-rate-high`, `swap-high`, or a dispatch's
  `disk-stop`, against none; the flags stima-api `with_local_resource.py` refuses a heavy lease on) is
  compared with the last state told, in `<state>/disk-pause.state` (`disk-pause.shadow.state` in shadow).
  A change is told once: `DISK-PAUSE on: <flag,...> free=<gb>GB swap=<gb>GB rate=<gbh>GB/h` or
  `DISK-RESUME: all clear free=... swap=... rate=...`; nothing when nothing changed. `CC_RW_PAUSE_EVENTS`
  is `shadow` (default: an `EVENT shadow: would emit to <path>: <line>` line in resource-watch.log
  only), `on` (appended to `CC_RW_EVENTS_LOG`, default `~/handoffs/ops-dispatch/events.log`, stamped
  `%Y-%m-%dT%H:%M:%S%z` as diskwatch stamps it; a failed append is an ERROR line and is told again next
  round) or `off`. Every snapshot line now has `swap=<gb>GB rate=<gbh>GB/h` (`?` when unreadable or
  unmeasured) after `disk_free`. Tests: T20, T21.
- **`resource-watch-judge.py`: one judge of resource-watch's log, reading the thresholds the script runs
  with.** The ops-dispatch spot-check carried its own copy (disk-low under 40 GB against the script's 60)
  and could not check `ALERT:swap`. The judge takes the script's defaults (pinned to the script by
  `tests/resource-watch-judge.py`) overridden by the installed LaunchAgent's `EnvironmentVariables`,
  checks each line's load, disk, disk-low, disk-emergency, mem, swap and disk-rate markers against its
  own numbers, and the pause chain (no two pauses or resumes in a row in one mode, no lease-holding
  numbers after a DISK-RESUME). Installed beside the script; `--log/--plist/--lines` for a hand check.
- **`stall-watch.py` flags a permission prompt, plan approval, folder trust or AskUserQuestion menu nobody
  answered (EL-T921, shadow by default).** A `Do you want to proceed?` prompt with its numbered Yes/No
  options, a plan approval, a folder-trust dialog or an AskUserQuestion menu, live at the bottom of a pane
  with no input box below it, is aged per (session id, prompt fingerprint) from its first sighting; past
  `STALL_PROMPT_MINUTES` (10) it is flagged with its age, once per prompt instance: a
  `## EL-T921-PROMPT-STALL <session>` block in `STALL_INBOX` with `STALL_APPLY=1`, a `would alert prompt`
  line in shadow. While it stays, a `still on screen` log line at most every `STALL_PROMPT_REALERT_MINUTES`
  (120), never a second inbox entry. Malformed stored prompt entries are dropped, never raised on. No founder-device push channel exists, so
  that is logged only. A state written before this change is re-read once, so a prompt whose screen never
  changes is still seen. It never answers or types.
- **`stall-watch.py` detects sessions stalled by an account switch or rate limit (shadow by default).**
  Every 2 minutes (`com.cc-reaper.stall-watch`) it hashes each live session's pane and re-scans only a
  changed one for `hit your weekly limit`, `Remote Control disconnected`, `429`/`rate_limit` on an agent
  result, and an interrupt at an idle prompt (corroborated by `Login successful` or a fleet of them).
  With `STALL_APPLY=1` it appends one `## EL-T801-CI-HARDEN STALL <session>` block per (pane,
  fingerprint, session id) event to the inbox with the `claude --resume <id> --remote-control <name>`
  recovery command; with apply on it writes a mark (bounded from the event's first sighting) that
  `session-reaper.py` showed as `stalled:<fingerprint>` and kept (retired 2026-11-12, see Removed). Fingerprints match only Claude Code's own
  line shapes, and a failed tmux read keeps the earlier state. It never types into a pane (#5212): only `display` and `capture-pane` are reachable.

### Fixed
- **`resource-watch.sh`'s `swap-high` (and the `disk-rate-high` it shares) holds heavy leases only while swap
  is still being written, not on swap size alone.** macOS never shrinks swap after memory pressure ends
  (2026-10-30: 20.9 of 22.5 GB used at `kern.memorystatus_vm_pressure_level` 1), so the size-only flag never
  cleared and `with_local_resource.py` heavy leases stayed paused on a stale signal. The flag now needs swap
  over `CC_RW_SWAP_FLAG_GB` AND (pressure level >= 2 OR vm_stat `Swapouts` grew since the previous round,
  stored in the new `<state>/swapouts-last`; a lower count, a reboot's reset, is not growth). Over the limit
  with a readable calm signal clears it; with neither signal known (pressure unreadable, and Swapouts
  unreadable or no stored sample yet) the flag and its `disk-rate-high` stay as they were. A first round with
  a readable pressure under 2 clears it, and the next round re-sets it if Swapouts grow. `swap-high` now reads
  `<epoch> swap=<gb> limit=<gb> pressure=<n|?> swapouts=<n|?>`. Every snapshot line carries the decision as
  `swap_hot=1|0|?` after `rate=`; `resource-watch-judge.py` requires `ALERT:swap` exactly on `swap_hot=1`,
  accepts either on `?`, counts a lease after `DISK-RESUME` by the same field, and keeps the size-only rule for
  lines without it. Test seams: `CC_RW_VM_PRESSURE_LEVEL`, `CC_RW_SWAPOUTS` (set but empty = unreadable).
  Tests: `tests/resource-watch.sh` (T17w-T17q, T21b/d/e), `tests/resource-watch-judge.py`.
- **`worktree-janitor.sh` stops rescanning sessions before every removal, reads a dirty tree's status
  once, and archives an ignored `*.log` instead of keeping its tree.** Each scheduled sweep spent its
  1800 s removal budget with ~72 trees unexamined (~23 s a tree): before every candidate the removal
  path took the session scan (which restarts the transcript cache) again. The session scan is now
  reused while younger than `CC_WJ_RECHECK_FRESH_SECONDS` (120), as the trim path already did; the
  claim checks stay per tree, and the machine-wide holder `lsof` scan (~0.2 s) and the launchd read
  (~0.2 s) still run before every removal, matched by path prefix, so a process whose cwd is deep
  inside a tree keeps it. A dirty tree's `git status --ignored` was read twice in a row (inventory,
  then the wip check); the second reuses the first, while the read that decides the removal still
  asks git again. A gitignored file named `*.log` (`.npm-ci.log`, `step0.log`, a hand-named tee log)
  goes through the `archive:` path: it is copied to `CC_WJ_ARCHIVE_DIR` under
  `CC_WJ_ARCHIVE_MAX_BYTES` and named in the removal log, and a log over the cap keeps the tree. An
  untracked `*.log` that git does not ignore, any other ignored entry and a credential-shaped name
  (`.env.log`) keep the tree. This ends the `top-level-log` rule on probation. Tests:
  `tests/worktree-janitor-throughput.sh`.
- **`resource-watch.sh` holds heavy leases while swap is high, and says so in its own `swap-high` flag.**
  Used swap over `CC_RW_SWAP_FLAG_GB` (default 18; swap is the disk writer behind the 2026-10-29 4-18 GB
  dips) writes `<state>/disk-rate-high` (now with `swap=<gb>`) and raises `ALERT:swap`; it also writes
  `<state>/swap-high` (`<epoch> swap=<gb> limit=<gb>`), removed once swap is read at or below the limit
  and left alone when swap cannot be read, so a consumer need not read "disk-rate-high" as falling disk free.
  `CC_RW_SWAP_USED_GB` replaces the sysctl read for tests.
- **`worktree-janitor.sh` examines worktrees within its budget again, and one applying sweep runs
  per scope at a time.** On 2026-10-29 every apply run logged `budget exhausted ... removed=0`: the
  inventory read `git status --ignored` for all ~143 stima-api worktrees before the budgeted loop
  (41-58 s each under the LaunchAgent's Background policy at load 46), so the budget was gone
  before the first worktree was judged. Each worktree's status is now read when the loop examines
  it, after the budget check; every gate reads the same line it did. Applying sweeps (scheduled,
  SessionEnd, `--apply`, disk-janitor's trim) take a sweep lock before any scan and end with
  status 0 when a live sweep holds it, instead of up to 8 of them each paying the machine-wide
  lsof and session scan (about 7 minutes) to defer at the repository lock. The lock is per scope:
  a run over every repository takes `<state>/worktree-janitor-sweep.lock`, a run given `--repo`
  takes `<state>/worktree-janitor-sweep-<cksum of its repositories>.lock`. One machine-wide lock
  let the per-repository SessionEnd sweeps hold it about 79% of the day, so the hourly sweep and
  its pressure trim never ran.
- **A stuck or stopped reclaim can no longer silence the disk guard (stima-api #5886).**
  `resource-watch.sh` writes `<state>/resource-watch.heartbeat` first in every round, ends a round
  past `CC_RW_ROUND_MAX_SECONDS` (240) by its own tree (never the detached act, `ALERT:round-overrun`),
  and treats a stopped (`T`) act or act child as an operator hold: ERROR and `ALERT:disk-act-held`
  every round, never signalled. `reclaim-byproducts.sh` runs the go cache before the scratchpad
  phase, bounds that phase to `CC_RB_SCRATCH_BUDGET_SECONDS` (900) with a cursor (what it does not
  reach is kept), alerts (`ALERT:byproducts-lock-held` / `-old`, exit 1) instead of exiting 0 when
  the lock holder is stopped or older than `CC_RB_LOCK_MAX_AGE_SECONDS` (10800), and gives
  `--go-cache` / `--go-cache-cap` their own lock. See `docs/disk-guard-watchdog.md`.
- **`resource-watch.sh` runs its low-disk act detached, so a long reclaim no longer stops the
  watch (stima-api #5886, EL-DISK-ROOTFIX-1356 D1).** The act ran in the foreground of the launchd
  job; on 2026-10-24 one (pid 55146) ran 3h34m and launchd started no round in that time: no
  samples, no go cache cap, no alerts from 10:35. The act is now `resource-watch.sh --act` in its
  own process group under nohup, under the single-instance lock `<state>/disk-act.lock` (atomic
  `mkdir`; a dead or non-act pid is a stale lock and is taken over without being signalled). Past
  `CC_RW_ACT_MAX_SECONDS` (5400) the next round logs ERROR, raises `ALERT:disk-act-overrun` and
  ends the act's process tree by pid (`pgrep -P` walk, TERM, KILL after
  `CC_RW_ACT_KILL_GRACE_SECS`, 10). The every-round go cache cap is bounded by
  `CC_RW_GO_CAP_MAX_SECONDS` (120) the same way. Snapshot lines carry `ACT:started:<pid>` and
  `ACT:running:<pid>`.

### Changed
- **Disk tiers in `resource-watch.sh` move up for a measured 25 GB/h** (54.5 GB to 23.5 GB free in
  73 minutes on 2026-10-24): `ALERT:disk-low` under 60 GB (was 40), the act under 40 GB (was 25),
  and a new emergency tier under `CC_RW_DISK_EMERGENCY_GB` (20) that raises `ALERT:disk-emergency`
  and writes `~/.cc-reaper/state/disk-emergency` for other tools to read, removed above the line.
  `CC_RW_DISK_ALERT_GB` and `CC_RW_DISK_ACT_GB` keep their names.
- **Disk write rate (D7).** Each round appends `<epoch>\t<free KB>` to
  `~/.cc-reaper/state/disk-free-samples.tsv` (48 hours kept) and measures GB/h over the last hour
  (`CC_RW_RATE_WINDOW_SECS`, 3600): above `CC_RW_RATE_ALERT_GBH` (10) `ALERT:disk-rate`, above
  `CC_RW_RATE_FLAG_GBH` (20) also `~/.cc-reaper/state/disk-rate-high`, removed when a measured rate
  is at or below it. The line carries `disk_rate=<GB/h>`.

### Added
- **`reclaim-byproducts.sh` runs as a single instance (`CC_RB_LOCK_DIR`).** The launchd `--if-stale`
  run and resource-watch's low-disk run overlapped for hours on 2026-10-24 (stima-api #5886). Every
  mode that removes something now takes an atomic `mkdir` lock
  (`~/.cc-reaper/state/reclaim-byproducts.lock`, pid inside); a live holder makes the second run log
  one line and exit 0, a lock whose pid is dead is taken over and logged, and the lock is released
  on exit, INT and TERM only by its owner. `--dry-run` takes none.
- **`worktree-janitor` puts two trivial pins on probation, and honours a deny-list.** A top-level
  `*.log` file and a `.claude/skills` or `.claude/commands` symlink into the primary checkout kept
  landed worktrees (stima-api #5886). With `CC_WJ_NEW_RULES_MODE=spotcheck`, the default, every
  decision stays as before, and what these rules would trim is appended to
  `~/.cc-reaper/logs/spotcheck-worktree-janitor.log`; `auto` lets them decide. `CC_WJ_DENY_NAMES`
  (default `homepage uiux verify-signin-redesign`) names trees nothing may trim or remove. A run
  with nothing to trim answers that first. A budgeted sweep now examines each repository's
  worktrees largest first (`CC_WJ_ORDER=largest`, the default; `path` is the old order), by the
  sizes growth-watch and the janitor already measured, cached in `worktree-sizes.tsv`; no new
  `du` pass, and every gate still applies to every tree.
  A session record the janitor cannot read (a torn `<pid>.json`, a Codex claim with no task row,
  an unreadable transcript) no longer keeps every worktree: on 2026-10-24 eight such records each
  kept all ~120 trees, and the 10:35 sweep freed 0 B. With `CC_WJ_UNKNOWN_SESSION_SCOPE=tree`,
  the default, it keeps the trees its readable remains name (a process cwd or raw `cwd` string,
  as written and resolved through symlinks; a Claude project directory; a fixed-string mention
  in its transcript's current two user turns) and every tree active within the session grace, as
  `KEEP(session-unknown:<record>)`, logged once per record with the trees it kept; every other
  gate is unchanged, and a tree bound for `refs/wip` stays kept. A live record (a live pid's
  `<pid>.json`, an active Codex claim, a live session's transcript) whose transcript cannot be
  found or read keeps every tree, since a live session can work anywhere by absolute path; so
  does a project directory name over 200 characters, a live `<pid>.json` whose pid is missing or
  names another process (its session id may be another session's), and an active Codex claim
  with a rollout path that holds a space or glob character. It is on probation too: under
  `spotcheck` decisions stay as before and the trees it would free are logged as
  `rule=session-unknown-per-tree`; `global` restores the old behaviour.
- **`disk-janitor`'s low-disk act reaches its tools, and prunes node-modules templates in spot-check mode.**
  The go cache hook defaulted to `~/.claude/hooks/reclaim-byproducts.sh`, which never existed, so
  the act logged "skipped" (stima-api #5886). It now defaults to the installed
  `~/.cc-reaper/reclaim-byproducts.sh`, and a missing hook is an ERROR line in the log and the
  alert. A new step drops node-modules templates unused for 7 days; it starts as
  `CC_DJ_NEW_STEPS_MODE=spotcheck`, logging path, size and per-path lsof to
  `~/.cc-reaper/logs/spotcheck-disk-janitor.log` and deleting nothing. Under 20GB free the act
  cooldown is 3300s. CI: `tests` runs the disk and worktree janitor suites on macos-latest.
  Under 20GB free a second new step, rule `go-build-age`, deletes go build cache entries (regular
  files in the `00`..`ff` subdirectories of `go env GOCACHE` or `CC_DJ_GO_BUILD_DIR`; never
  `README`, `trim.txt` or a symlink) unused for `CC_DJ_GO_BUILD_MAX_AGE_MIN` (120, minimum 60)
  minutes, by mtime, which Go refreshes hourly on use. Same `CC_DJ_NEW_STEPS_MODE` gate: spot-check
  logs count, bytes and run id and deletes nothing; auto deletes without a per-file lsof.
- **`worktree-janitor` walks a directory an `archive:` pattern reaches, instead of pinning it.**
  git lists stima-api's ignored `.codex/evidence/` as one collapsed entry, so
  `archive:.codex/evidence` could not copy the records inside it and kept 25 landed worktrees
  (20.3G) for 1.33G of records on 2026-10-18 (stima-api #5284). Each file in such a directory is
  now judged as a named ignored file is: archivable records are copied before the removal, and a
  subdirectory a plain line declares is discounted whole when the only `archive:` patterns
  reaching it are wildcard-free ancestors. A file over the limit, a credential-shaped name, a
  symlink, an undeclared file, a failed walk or one past 1000 files keeps the worktree, named.
- **`worktree-janitor` keeps a worktree a launchd job runs from (`CC_WJ_LAUNCHAGENTS_DIRS`).**
  `tech.stima.event-gateway-feed` ran `mac_feed.py` from a worktree the new pushed-work reclaim
  removed; between its runs it has no process, so no holder scan saw it, and it exited 2 every
  minute for 16 hours. Every plist in `~/Library/LaunchAgents`, `/Library/LaunchAgents` and
  `/Library/LaunchDaemons` (`*.disabled*` skipped) is now read, and a worktree containing a path
  it names is `KEEP(launchd-target:<Label>)`, in the report and again right before a removal.
  An unparseable plist keeps every worktree (`KEEP(launchd-scan-unknown)`). A plist whose
  program or interpreter script does not exist is reported as
  `launchd-missing-program:<Label> <path>`, never unloaded or edited. Paths are found the way a
  shell reads them: inside quotes, after `;` `&` `|` `( ) < >`, in a value spanning several lines,
  and under `~/` or `$HOME/` (the plist's `UserName` home, else the janitor's).
- **`worktree-janitor` reclaims work origin already holds (`CC_WJ_RECLAIM_PUSHED`, default on).** A
  clean worktree whose HEAD is in a branch origin lists now is `REMOVABLE(pushed)`; one with only
  tracked edits or untracked files is `REMOVABLE(wip-pushed)` after a snapshot reaches
  `refs/wip/macmini/<worktree>-<UTC stamp>` and is read back (`--apply` only; a report prints
  `would push wip`). The report summary adds `estimated-reclaimable`. `wip-backup.sh` never
  deletes those snapshot refs. Set `CC_WJ_RECLAIM_PUSHED=0` for landed-on-base only.
- **Disk guard in `resource-watch.sh`.** Every 10 minutes: free space under `CC_RW_DISK_ALERT_GB`
  (40) raises `ALERT:disk-low` and a notification; under `CC_RW_DISK_ACT_GB` (25) it runs
  `worktree-janitor.sh --scheduled` then `reclaim-byproducts.sh`, at most once per
  `CC_RW_ACT_COOLDOWN_SECS` (1800), output in `resource-watch-act.log`. The launchd job now carries
  a PATH with `/opt/homebrew/bin`.
- **`reclaim-byproducts.sh --go-cache-cap`** (run by resource-watch every 10 minutes): above
  `CC_GO_CACHE_MAX_GB` (20) the go build cache loses files oldest-mtime-first down to
  `CC_GO_CACHE_TARGET_GB` (12), never one modified within `CC_GO_CACHE_MIN_AGE_MIN` (60). The age
  trim is now `BYPRODUCT_GO_CACHE_TRIM_HOURS` (default 24, was 3 days) and a full reap also runs
  `go clean -testcache`.
- **Session temp reaper** (in every full `reclaim-byproducts.sh` run): scratchpad
  `tasks/*.output` over 200 MiB, idle 24h and held by no process, and the `tmp/` of finished
  (`done`/`stopped`/`failed`) `~/.claude/jobs/*` idle 24h. A directory named `push` is never entered.
- `docs/spotlight-exclusions.md`: what keeps a folder out of Spotlight on macOS 26 without root.
- **`session-reaper.py` keeps sessions whose work the process tree cannot show.** The reaper
  only ever keeps more with these gates, never reaps more:
  - `subagent-active`: a subagent or workflow transcript was written recently;
  - `handoff-pending:relay#N`: a request is pending for a claimed issue;
  - `handoff-pending:prompt`: a question to a person is on screen;
  - `handoff-missing:<file>`: a handoff named in the last message does not exist.

  Before `/exit` it writes `REAPED_DIR/<tmux>.json` with the resume command. The report gains the
  columns "held only by background shells" and "kept only by new gates".
- **`session-reaper.py` closes finished Claude Code sessions in tmux (opt-in, report-only by
  default).** Every 30 minutes `com.cc-reaper.session-reaper` keeps any session that is busy,
  recently active, running background work, waiting on a person, protected, not yet done
  (`SESSION-DONE:` line or every claimed issue closed) or holding unpushed work. Otherwise it types
  `/exit` at an empty prompt (Stay if the background-task menu appears), kills the tmux session,
  and verifies the process tree, tmux session, session file and worktree locks are gone; a failure
  notifies, comments on a tracking issue and exits 1. Installed by hand (README, "Session reaper").
- **`wip-backup.sh` pushes Claude worktree WIP to `refs/wip/macmini/<branch>` every 10 minutes
  (opt-in, #85).** Worktrees with a live `claude` cwd or a change in the last 6 hours are
  snapshotted (HEAD plus staged, unstaged and untracked non-ignored files, built in a temporary
  index, files over 20 MB left out) and pushed only on change, force-updating only their own ref.
  A ref is deleted once no worktree holds the branch and it is merged, or gone everywhere for 72
  hours. Branches are never deleted. Scratchpad pruning stays with `reclaim-byproducts.sh`.
  `com.cc-reaper.wip-backup` is installed by hand (README, "WIP backup"), not by `install.sh`.

### Changed
- **The growth targets template no longer lists `~/.Trash`.** macOS privacy protection
  denies it to a LaunchAgent without Full Disk Access, so the first scheduled run recorded
  `denied` for it and would have every six hours after; an interactive `du` of the same
  path prints a silent 0.
- **`CC_DJ_GO_CACHE_TRIM_DAYS=off` leaves the go build cache to another reclaimer.** One
  cache, one owner: where a faster reclaimer already trims it (on the reporting host, the
  skills repository's `reclaim-byproducts`, every three hours), the weekly clean logs that
  and does not run `go` at all. It is not counted as a `SKIP`.
- **`disk-janitor --clean` trims the go build cache by age instead of emptying it.** The
  weekly `go clean -cache` removed 28.6 GB on 2026-09-13 and 10.8 GB on 2026-09-20 on one
  host, and every session rebuilt from cold: three days later 14 GB of the 27 GB cache was
  that rebuild, never used again, against a 6 GB hot set. It also ran beside builds in
  progress and removed the subdirectories they write into. The target now deletes only
  entries (`<hash>-a`, `<hash>-d` in the two-hex-digit subdirectories of `go env GOCACHE`)
  unused for `CC_DJ_GO_CACHE_TRIM_DAYS` days, default 3 - the files Go's own five-day trim
  removes, sooner - keeps the top-level files, and is a counted `SKIP` while a go build,
  test or toolchain process runs, or when `go`, the cache path or the retention is unusable.
- **Scheduled worktree sweeps can prove landing by merged PR.** launchd starts agents with
  `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, where `gh` is not installed, so the six-hourly sweep
  never proved a squash-merged worktree landed by PR: 0 `landed=pr` in scheduled logs against 54
  from session sweeps on one day. An executed run now appends `CC_WJ_TOOL_DIRS` (default
  `/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin`) to PATH, never prepending, and a run that
  still cannot find `gh` says so once. Sourcing the script leaves PATH alone. With `gh` found,
  the scheduled sweep also applies the abandoned rule (unlanded, clean, idle 168 hours, no pull
  request ever opened) across every root; until now only session sweeps could, in their own
  repository. Removal keeps the branch.
- **A sweep that defers to a live sweep exits 0.** Removal and trim sweeps take the same
  per-repository lock; a run that finds a live holder removes nothing there and leaves the
  repository to the next sweep. Counting that as a failure put 14 false `status=1` lines in
  one day's session log. A lock that cannot be taken, including one whose parent directory is
  missing or unwritable, still fails the run.
- **`disk-janitor --clean` prunes builder cache unused for a week.** It runs
  `docker builder prune --force --filter until=168h` when the daemon is reachable. BuildKit never
  prunes a record a running build holds, and anything used within 168 hours stays. This replaces
  `--orbstack-clean`, which required a runner-drain proof nothing produced and refused while any
  `ci-runner-*` container existed, which on the host that needed it was always. `--orbstack-clean`,
  the drain-proof and protected-container settings, and `hooks/lifecycle-reclaim.sh`, which nothing
  called, are removed; the installer deletes a deployed `lifecycle-reclaim.sh`.
- **LaunchAgent replacement and private-temp recovery are fail-observable.** Installer updates now
  wait until an asynchronously retiring old job is actually absent before registering its
  replacement. Each janitor run also removes dead-owner transcript projection directories left
  when launchd escalates past shell traps; fresh unmarked and live-owner directories are retained.
- **Transcript claim matching now scales with transcripts, not transcript/worktree pairs.** The first candidate query in an activity snapshot materializes a private normalized tool-input projection; later candidates use fixed-string matching without starting another Python interpreter. Persistent indexes remain offset-only, pre-removal refreshes still rebuild activity state, malformed relevant records retain the exact fail-closed parser, non-UTF-8 path bytes round-trip, and signal/exit cleanup removes projections from interrupted runs.
- **`worktree-janitor` reclaims only landed, idle, unheld, unclaimed worktrees.** The previous gate (clean + no process cwd from a `pgrep` subset + not detached) classified a worktree REMOVABLE while a session was editing it through `git -C`, and removed checkouts whose work had never reached the base. Now: machine-wide `lsof` of every cwd **and every open file**, each bounded and each failing closed on an empty or failed scan; verified-live Claude and Codex registry/tool-call claims as an independent veto; `CC_WJ_IDLE_HOURS` (default 48, a malformed value refuses the run); landing proven against a freshly fetched base by ancestry, `git merge-tree` content, or a merged PR at this exact head SHA whose merge commit is still on the base; a detached HEAD needs ancestry. Harness claims, holders, contents and idleness are asked again immediately before each removal. Superseded: "an unpushed branch is still removable".
- **The LaunchAgent monitor no longer selects by CPU.** Its runaway-CPU override killed any PPID=1 process at 80% CPU for three minutes whose command line contained `node`, `npx`, `mcp`, `bun`, `codex` or `claude` anywhere. All six kills in a live `monitor.log` (2026-09-10/11) were pytest runs and session scratchpad scripts - background work Claude Code reparents to launchd, carrying `/private/tmp/claude-501/` paths - and its age gate failed open on an etime it could not parse. Orphans the family sweep names (`mcp-server`, `npm exec mcp-`, stream-json, Codex CLI, agent-browser, Puppeteer) are still reaped; a hot orphan it does not name, such as a bare `node …/index.js` MCP server or `npm exec @playwright/mcp`, is no longer reaped by any scheduled path. `CC_RUNAWAY_ORPHAN_MIN_SEC` is gone.
- **`claude-guard`'s runaway phase signals each re-checked MCP server alone.** It signalled the selected PID's whole process group - a shared MCP server started by a Claude CLI took the CLI, its stream-json subagents and sibling servers with it - on one CPU sample, reading process age as time spent hot, and it selected applications and dev servers: on one host its LaunchAgent signalled ChatGPT.app and cmux.app, the terminal the sessions ran in. Now it selects a process only when the process itself is a known shared MCP server - its executable, or what a package runner or interpreter runs, never a name somewhere in its arguments (a session whose `--settings` named `claude-mem` qualified) - and only once it has used at least `CC_RUNAWAY_CPU` percent of every interval between guard runs for `CC_RUNAWAY_MIN` minutes, measured from CPU-time samples kept in `~/.cc-reaper/state/runaway-samples.tsv` (`CC_RUNAWAY_SAMPLES_FILE`) and a process listing that carries no argument text; a gap of more than 20 minutes between runs starts a streak over. It re-reads each PID after at least three seconds, signals only if the command is unchanged and still over `CC_RUNAWAY_CPU`, and signals that PID alone. A stall is signalled 60 to 70 minutes after a run first sees it; `cc-monitor` reports it sooner. `--dry-run` records no samples, and a zero `CC_RUNAWAY_CPU` or `CC_RUNAWAY_MIN` falls back to its default. `_claude_pgid_kill` loses its `force_target` argument, and `cc-monitor` names `claude-guard` as the remedy only for a known shared MCP server. A sample dated after the run reading it, or whose streak starts after the sample was taken, is refused, so a clock set back starts the streak over. A run that cannot record this run's samples - it cannot create the file, cannot write it to the end, or cannot put it in place - keeps the previous samples, prints `WARNING: cannot record runaway samples at <path>; selecting nothing.` on stderr and says the same in its own report, and selects nothing: a measurement that could not be taken authorises no kill. A `CC_RUNAWAY_SAMPLES_FILE` with no directory part names a file where claude-guard runs, not a directory to create.
- **`install.sh` sources the deployed copies, and never stops over the rc file.** Shell rc lines read `[ -r "$HOME/.cc-reaper/claude-cleanup.sh" ] && source ...` instead of naming the checkout the installer ran from, which under worktree-per-session was a task worktree that reclamation removed - every shell printed errors and the commands were missing. An update replaces a line in the old generated shape in place (printing it) when nothing else names the script; beside the current line, a second stale line or any other line naming the script it changes nothing and prints the change, because removing a line can change what the lines around it mean. It adds the current line when the old one is commented out, leaves a commented-out current line off, and backs the rc file up before any change - never a file the run itself created - keeping its mode, ACL and extended attributes on a rewrite. A symlinked, hard-linked, unreadable or unwritable rc file is left alone with the change printed, and the installation completes.
- **`install.sh` deploys every script by rename.** The stop hook, the monitor and the scripts under `~/.cc-reaper/` were overwritten in place with `cp`, which can hand a run already reading one a mix of old and new bytes; each is now written beside the destination and renamed over it.
- **`disk-janitor --clean` removes no docker image.** Dangling images are reported (count and review command), like unreferenced volumes. On a shared host an untagged image is another user's build.
- **`.worktree-regenerable`** - a repository declares its own runtime byproducts, read from the fetched base (never the worktree), with patterns that name no path dropped and reported, and credential-shaped files inside declared directories or caches still keeping the worktree. The report names what keeps each one.

### Added
- **`archive:` lines in `.worktree-regenerable` let a hand-written record leave with its
  worktree.** stima-api's staging preflight requires an ignored, hand-written
  `.canary-window-plan` in every task worktree. Nothing rebuilds it, so it kept 14 landed
  worktrees on 2026-09-24, and ten more each day. A file named by `archive:<pattern>` no
  longer keeps its worktree when it is a regular file, is not credential-shaped, and is at
  most `CC_WJ_ARCHIVE_MAX_BYTES` (1 MiB). Before `--apply` removes the worktree, the janitor
  copies the file into a new directory under `CC_WJ_ARCHIVE_DIR` (default
  `~/.cc-reaper/archive`), compares the copy byte for byte, and records it in `index.tsv`.
  Any failure keeps the worktree. The list comes from the same fresh read as the recheck
  before the removal. `archive:` is asked before a plain declaration, and a directory a
  plain line discounts whole keeps its worktree while an `archive:` pattern may name a path
  inside it. An older janitor drops the line as a pattern that names no path.
- **An accepted task's worktree is reclaimed without the idle and session windows.** A dev
  loop that knows a task was accepted and is live writes `claude-task-done` into the
  worktree's git dir, beside `claude-task-worktree`; only its `head=` line is read. When the
  tree is clean and the file holds exactly one well-formed `head=` naming the current HEAD, on
  a branch, the sweep does not ask for the recent-session lease and uses an idle window of 0
  hours, and the report prints `done: claude-task-done at HEAD <sha>`. Holders, live claims
  (including one read after a lease answer), contents, landing, git state and the rechecks
  before removal still decide, and the annotation is read again before removal. A stale,
  malformed or detached annotation is ignored. The branch is kept.
- **`disk-janitor --check` says which path grew.** A fall in disk free named no path, so
  every incident began with a manual `du` hunt. The hourly check now runs `growth-watch.py`
  over the targets in `~/.cc-reaper/growth-targets.tsv` (label, path, owner, optional alert
  GB): directories, glob-expanded directories sampled one key per match, and Docker
  categories and volumes from one `docker system df` call each. A key is measured at most
  once per `CC_DJ_GROWTH_INTERVAL_HOURS` (6), oldest first, under `nice`, within
  `CC_DJ_GROWTH_BUDGET_SECONDS` (240) per run; samples stay 14 days in
  `state/growth-samples.tsv`, and a target that cannot be read records its status, never
  zero. A key or label total that grew by its threshold (default 5 GB) against a day-old
  sample logs `ALERT:growth` with the owner and posts one cooldown-gated notification; each
  sampling run logs its top three growers. Without `python3` the step is a counted `SKIP`.
  The installer ships a generic targets file and keeps an edited copy.
- **`resource-watch` flags a sudden fall in disk free.** Each run records `<epoch> <free GB>` in
  `~/.cc-reaper/state/disk-free-samples`, keeping the last 12, and when free space fell by at
  least `CC_RW_DISK_DROP_GB` (default 10; `0` disables) against the newest sample 25 to 45
  minutes old, it logs `ALERT:disk-drop` and notifies under the per-metric cooldown. Fast growth
  is flagged before the percentage floor is reached.
- **Recent-session lease and `--claims` observability** — releasing a Claude pid or Codex writer lock no longer makes an already-old worktree immediately removable. Codex `updated_at`/`archived_at` and Claude transcript activity create a separate 48-hour lease (`CC_WJ_SESSION_GRACE_HOURS`), reported as `KEEP(recent-session)`. `worktree-janitor --claims [id|path]` shows live claims and recent leases with state, age, and remaining grace without fetching or changing anything.
- **Shared Claude/Codex worktree policy** — `~/.cc-reaper/worktree-janitor.conf` owns the 48-hour window and separate SessionEnd/scheduled apply switches; `worktree-session-end.sh` is the thin hook for both harnesses. A low-priority LaunchAgent runs `--scheduled` every six hours plus at load. The installer migrates Claude's global hook, boots out and archives the legacy Claude worktree LaunchAgent, and can configure explicit Codex repositories through `CC_REAPER_CODEX_REPOS`; checked-in Codex hooks remain the preferred integration. `--landed PATH` exposes the same ancestry/content/exact-PR proof read-only to attached-resource reapers, and the cleanup task's own inventory tool calls no longer pin every path it examines (its cwd remains protected).
- **`worktree-janitor --session`** - a SessionEnd hook that sweeps the session's repository detached (fork, then `setsid`), under a per-repository lock, with a run record (start, elapsed, free space before and after). Keeps the session's own checkout; reports unless `CC_WJ_SESSION_APPLY=1`. Closes the gap `janitors-that-can-see` recorded as needing a TCC-capable process: the session is one.
- **`docs/worktree-reclamation.md`** - the method, the three landing proofs, and five ways a reclaimer silently reclaims nothing.
- **Runaway-CPU override in the LaunchAgent monitor** (`launchd/cc-reaper-monitor.sh`) — a final pass that reaps a PPID=1 orphan sustaining high CPU **regardless of the protected/MCP whitelist**. Closes a real gap: on 2026-06-13 an orphaned `@cloudflare/mcp-server-cloudflare` (whitelisted by name in **both** this monitor and `proc-janitor/config.toml`) burned a full core for ~9h and overheated the machine, because the name-based whitelist is CPU-blind. Four gates keep false kills near-impossible — PPID=1 (parent already dead), `ps %cpu >= CC_RUNAWAY_CPU` (default 80), `etime >= CC_RUNAWAY_ORPHAN_MIN_SEC` (default 180s, reuses the existing `etime_to_seconds` helper), and a 3-second re-sample still over threshold (a one-shot spike is not a runaway). Idle shared MCPs (~0% CPU) and freshly-spawned orphans are never touched. New env var `CC_RUNAWAY_ORPHAN_MIN_SEC` (seconds; distinct from minutes-based `CC_RUNAWAY_MIN`). Verified end-to-end: the daemon kills an aged synthetic runaway orphan under default config while leaving young/idle processes alone.
- **`install.sh` HOME-resolution guard** — an empty `$HOME` (e.g. under `sudo`) previously made `sed "s|__HOME__|$HOME_DIR|"` emit a broken `/.cc-reaper/...` path, installing a LaunchAgent that could never find its script and failed every run with `last exit code = 78 (EX_CONFIG)`. The installer now falls back to `dscl . -read .../NFSHomeDirectory` and fails fast if home is still unresolved, rather than silently installing a broken path.
- **Resource & disk janitor suite** — three system-level janitors beyond process hygiene (`shell/resource-watch.sh`, `shell/disk-janitor.sh`, `shell/worktree-janitor.sh` + four LaunchAgents, all `Nice 10` / `LowPriorityIO`):
  - `resource-watch` — 10-min single-pass load/CPU/memory/disk snapshot with threshold-gated macOS notifications (`CC_RW_*` env config, per-metric 60-min cooldown).
  - `disk-janitor` — hourly **read-only** `--check` (disk free % + Time Machine local-snapshot pin detection) and Sunday-04:00 `--clean` of rebuildable-only caches (go/yarn/pip/brew/bun/Spotify/ShipIt/CoreSimulator + `docker system prune -af`, never `--volumes`) plus gated TM snapshot thinning.
  - `worktree-janitor` — manual multi-repo git worktree inventory with dual safety gate (dirty or active-process-cwd ⇒ KEEP), dry-run by default, `--apply` to remove; branches/commits never deleted.
  - `install.sh` now installs the three scripts to `~/.cc-reaper/` and loads the four LaunchAgents.
  - **Hardening baked in before merge (2026-06-10 live-smoke + adversarial review)** — stubbed tests passed while live runs exposed environment-semantics bugs; all fixed with regression tests:
    - `resource-watch` memory metric read vm_stat's `Pages stored in compressor` (pre-compression — reported 56 GB on a 36 GB machine); now reads `Pages occupied by compressor` and honors vm_stat's own header page size over `hw.pagesize`.
    - `disk-janitor` measured `df -P /` — the sealed APFS system snapshot that reads ~93% free regardless of real usage; now measures `/System/Volumes/Data` (env-overridable via `CC_DJ_VOLUME`) for both threshold checks and TM-thinning freed-space accounting.
    - `worktree-janitor` ran one `lsof` per candidate pid; any vanished pid (routine pgrep→lsof race) was misread as failure, conservatively marking EVERY worktree `active`. Now one batched `lsof` per run, vanished pids simply absent, plus cwd dedup before symlink resolution.
    - Clean-target failures were swallowed by `| tee` (pipeline exit = tee's); exit codes are now captured before logging, so a failing `go clean`/`brew cleanup`/`docker prune` is logged as non-zero instead of success.
    - Healthy `resource-watch` runs leaked exit 1 from a false tail-test (`[ breach ] && notify`), making launchd record every 10-min run as failed; snapshot now returns 0 deterministically.
    - osascript notification strings escape embedded quotes/backslashes; `_cc_dj_init_dirs` fails loudly to stderr instead of silently dropping all logging; ~28 subshell forks removed from the 144×/day resource-watch hot path (builtin `read`/`[[ =~ ]]` instead of `echo | awk`/`echo | grep`).
- **Stop hook safety layers** — `hooks/stop-cleanup-orphans.sh` now defaults to **PPID=1 orphan-only** cleanup (replacing fragile TTY filtering that broke under SSH/Docker/tmux), walks the process tree from `$$` upward and protects every ancestor PID, and exposes two new env vars:
  - `CC_STOP_HOOK_DISABLE=1` — skip all cleanup (no-op).
  - `CC_STOP_HOOK_AGGRESSIVE=1` — skip the PPID=1 check and fall back to PGID-member cleanup (ancestors + MCP whitelist still protected).
- **Stop hook MCP whitelist parity** — Hook now shares the full protected set with `shell/claude-cleanup.sh`, `shell/cc-monitor.sh`, `launchd/cc-reaper-monitor.sh`, and `proc-janitor/config.toml` (added Stripe variants `npm exec @stripe` / `mcp-server-stripe` / `stripe.*mcp`, plus `context7-mcp`, `chrome-devtools-mcp`, `mcp-remote`, `mcp-server-cloudflare`, `sequential-thinking`).
- **`tests/ppid-fallback.sh`** — Mock-based regression for `_cc_reaper_ppid_fallback()` covering PPID=1 selection and whitelist exclusions.
- **`tests/stop-hook-env.sh`** — Mock-based regression for `CC_STOP_HOOK_DISABLE` and `CC_STOP_HOOK_AGGRESSIVE` behavior in the Stop hook.
- **`cc-monitor --apply <module>`** — One-shot dispatch flag that runs sampling, prints the report, then dispatches one of `claude-cleanup`, `claude-guard`, `claude-guard-dry`, `proc-janitor-scan`, or `proc-janitor-clean` non-interactively. Cannot be combined with `--json` (exit 2); module exit codes propagate.
- **`cc-monitor` interactive optimization menu** — On a TTY without `--json`/`--no-prompt`/`--apply`, when the report contains `SAFE_TO_REAP` candidates or family-level heat, `cc-monitor` appends a numbered menu listing available cleanup modules with a `(recommended)` marker; destructive choices require a `[y/N]` confirmation. Modules whose binary is missing on PATH are hidden with an install hint. `--no-prompt` opts out.
- **Runaway-protected detection** — `cc-monitor` reclassifies any protected process matching `CC_RUNAWAY_CPU` (default 80%) for `CC_RUNAWAY_MIN` (default 60 min) from `DO_NOT_KILL` to family `runaway` / `ASK_BEFORE_KILL` and prints a dedicated `Stuck/runaway protected processes:` section with a copy-pasteable `kill <pid>` per entry. JSON output gains a `runaway_candidates` array.
- **`claude-guard` Phase 0.5** — Detects runaway protected processes via the same thresholds, prints the list, waits `CC_RUNAWAY_GRACE_SEC` (default 5) seconds for `Ctrl+C`, then PGID-kills with desktop notifications. Honors `--dry-run` and `CC_RUNAWAY_DISABLE=1` opt-out.
- **`CC_RUNAWAY_*` environment variables** — `CC_RUNAWAY_CPU`, `CC_RUNAWAY_MIN`, `CC_RUNAWAY_GRACE_SEC`, and `CC_RUNAWAY_DISABLE` for runaway tuning.
- **Dispatch banner** — `cc-monitor` prints `=== Dispatching <module label> ===` to stderr before executing a chosen module so the read-only report and the destructive action are visually separated.
- **`cc-monitor` command** — Read-only heat attribution monitor that samples process state, groups CPU pressure by process family, classifies findings as `SAFE_TO_REAP`, `ASK_BEFORE_KILL`, or `DO_NOT_KILL`, and supports `--once` plus `--json` output.
- **Agent process cleanup coverage** — `claude-cleanup` and the LaunchAgent monitor now detect stale or orphaned agent-browser, Chrome-for-Testing, Puppeteer temporary Chrome profiles, and Codex CLI/native process families.
- **`CC_AGENT_STALE_MINUTES` environment variable** — Configurable stale-age threshold for browser automation and detached Codex/MCP cleanup, defaulting to 360 minutes.
- **Pattern validation script** — `tests/agent-process-patterns.sh` validates positive and negative cleanup candidates without spawning or killing processes.

### Changed
- Protected pattern in both `cc-monitor` and `claude-cleanup` now also matches the `mcp-server-cloudflare` cmd form (the path-style `cloudflare/mcp-server` already covered the `@cloudflare/...` install layout).
- Module list iteration in `cc-monitor` switched from word-splitting to newline-delimited reads so it is robust regardless of shell IFS.
- proc-janitor config now targets orphaned agent-browser, Puppeteer profile, and Codex process patterns while explicitly whitelisting user/system apps and shared services.
- Shared MCP protection now includes Supabase and Stripe child process aliases such as `mcp-server-supabase`.
- README and Claude guidance now document the expanded safety boundaries and validation command.

### Fixed
- `cc-monitor` interactive menu now selects the correct module under both bash and zsh; previously, zsh's 1-based array indexing caused the indexed-access path to pick the wrong entry or empty.
- `cc-monitor` dispatch now resolves cleanup modules installed as sourced shell functions (the canonical install via `.zshrc`); the previous `eval command <name>` bypassed function lookup and returned `127`.
- `.gitignore` extended to exclude `.env`, `.claude/`, and the large `2026-03-07_x-claude-*.json` research dumps so workspace artifacts are not staged with `git add -A`. GitHub push protection caught one such accident before it landed.
- `cc-monitor` human mode now prints sampling progress immediately, so the default 60-second sample no longer appears stuck.

## [0.6.0] - 2026-03-24

### Added
- **`claude-fd` command** — Read-only file descriptor usage report for Claude Code sessions and VirtualMachine processes
  - Shows system FD limits (kern.maxfiles, kern.maxfilesperproc, ulimit)
  - Per-session FD count with `[FD-LEAK]` warning when exceeding threshold
  - VirtualMachine process FD monitoring (read-only, no kill — these are system-level)
- **FD-leak detection in `claude-guard`** — New Phase 0 (highest priority) kills sessions whose open FD count exceeds `CC_MAX_FD`
  - Priority order: FD-leak > bloated (RSS) > idle
  - Guard output table now includes FDs column
  - macOS desktop notifications for FD-leak kills
- **`CC_MAX_FD` environment variable** — Configurable FD threshold (default: 10000) with non-numeric value fallback
- **`_claude_process_fds` helper** — Reusable FD counter via `lsof -p`

### Context
Addresses the widely reported file descriptor exhaustion issue ([#29888](https://github.com/anthropics/claude-code/issues/29888), [#28896](https://github.com/anthropics/claude-code/issues/28896), [#37482](https://github.com/anthropics/claude-code/issues/37482)) where Claude Code leaks ~6,200 FDs/hour via VM processes, eventually causing system-wide "Operation not permitted" errors. Normal sessions use ~200-500 FDs; the 10,000 default threshold catches leaks well before system exhaustion.

## [0.5.1] - 2026-03-12

### Fixed
- **PGID kill now whitelists long-running MCP servers** — Stop hook and `claude-guard` previously killed ALL processes in a session's PGID group, including shared MCP servers (Supabase, Stripe, context7, claude-mem, chroma-mcp). When a session ended, its MCP servers were killed even if other active sessions were still using them, causing "disabled" status in those sessions.
- **New `_claude_pgid_kill` helper** — Extracted whitelist-aware PGID kill logic into a shared function used by both `claude-guard` (Phase 1 bloated + Phase 2 idle) and the stop hook. Iterates group members individually, skipping whitelisted MCP servers instead of blind `kill -- -$PGID`.

## [0.5.0] - 2026-03-12

### Added
- **`claude-guard` automatic session reaper** — Two-phase guard that kills bloated sessions (tree RSS exceeds threshold) and evicts excess idle sessions
  - Phase 1: Kill sessions whose tree RSS (process + all children/grandchildren) exceeds `CC_MAX_RSS_MB` (default: 4096 MB), regardless of idle/active status
  - Phase 2: Kill oldest idle sessions if count exceeds `CC_MAX_SESSIONS`
  - PGID-based process group termination ensures all child processes are cleaned up
  - macOS desktop notifications when sessions are reaped
  - `--dry-run` flag to preview without killing
- **`CC_MAX_RSS_MB` environment variable** — Configurable RSS threshold (default: 4096 MB) with non-numeric value fallback and warning
- **`_claude_tree_rss` helper function** — Reusable tree RSS calculator (process + children + grandchildren), extracted from `claude-sessions`

### Changed
- `claude-sessions` refactored to use shared `_claude_tree_rss` helper, reducing code duplication

## [0.4.1] - 2026-03-10

### Fixed
- **MCP server false-positive kills** — Long-running MCP servers (Supabase, Stripe, context7, claude-mem, chroma-mcp) were being killed by pattern-based fallback and proc-janitor, causing repeated disconnections across sessions
- **Overly broad patterns removed** — `node.*claude` and `node.*mcp` matched nearly any node-based MCP process; replaced with specific patterns that only target known short-lived orphans

### Changed
- Long-running MCP servers are now **whitelisted** in proc-janitor and excluded from pattern-based kill in stop hook and `claude-cleanup`
- PGID-based cleanup (primary) still handles session-scoped cleanup correctly — MCP servers are killed when their owning session ends, but not across sessions
- Updated README with explicit proc-janitor config update instructions

## [0.4.0] - 2026-03-10

### Added
- **PGID-based process group cleanup** — Primary detection method across all three layers
  - Stop hook uses session's PGID to kill all child processes (MCP servers, subagents) in one shot, catching unknown third-party servers without pattern maintenance
  - `claude-cleanup` finds orphaned process groups (PGID leader has PPID=1) and kills entire groups via `kill -- -$PGID`
  - LaunchAgent monitor uses PGID-first scanning with pattern-based fallback, avoids duplicate kills
- **Installer update mode** — Re-running `install.sh` detects existing installation and shows "Update" messaging; always overwrites hook/monitor scripts to latest version; shows config diff hint for proc-janitor

### Fixed
- **PGID group kill safety** — Previously matched groups by membership (any process containing "claude"), which killed Chrome and Cursor whose process groups contain `claude --chrome-native-host`. Now only kills groups whose **leader** matches `claude.*stream-json` (orphaned subagent) or `claude.*--session-id` (orphaned session)
- **`claude-cleanup` stream-json missing TTY filter** — Pattern-based fallback killed active sessions' subagents. Added `$7 == "??"` filter to only target detached processes
- **`node.*sequential` too broad** — Narrowed to `node.*sequential-thinking` across all layers to prevent matching unrelated node processes

### Changed
- All three cleanup layers now use a two-pass strategy: PGID-based (primary) → pattern-based (fallback for processes that escaped their group via `setsid()`)
- Stop hook excludes own PID and parent PID from group kill to ensure clean shutdown
- `claude-cleanup` output now shows separate counts for PGID-based and pattern-based kills

## [0.3.0] - 2026-03-09

### Added
- **LaunchAgent daemon** — Zero-dependency macOS native alternative to proc-janitor
  - `launchd/cc-reaper-monitor.sh` — Lightweight orphan monitor (PPID=1 detection)
  - `launchd/com.cc-reaper.orphan-monitor.plist` — LaunchAgent config (runs every 10 minutes)
  - Includes SIGKILL fallback for unresponsive processes and log rotation
- **PPID=1 orphan detection** in `claude-cleanup` — Catches orphans reparented to launchd after crashes, complementing existing TTY-based filtering
- **CPU metrics** in `claude-ram` — All sections now show CPU% alongside RAM
- **Orphans section** in `claude-ram` — New `--- Orphans (PPID=1) ---` section for quick visibility
- **Interactive daemon choice** in installer — Users choose between proc-janitor (feature-rich) and LaunchAgent (zero-dependency)

### Fixed
- **proc-janitor whitelist too broad** — `"node.*server"` was matching `node.*mcp-server`, preventing daemon from cleaning MCP server orphans. Narrowed to `"node.*(dev-server|http-server|next.*server)"` to only protect actual web dev servers

### Updated
- **Broader MCP pattern coverage** across all layers (shell, stop hook, proc-janitor):
  - `npx.*mcp-server` — Catches third-party MCP servers installed via npx (Cloudflare, GitHub, etc.)
- **Installer** now 5-step flow with input validation and context-aware help output

## [0.2.0] - 2026-03-08

### Added
- **`claude-sessions` command** — Lists all active Claude Code CLI sessions with per-session details:
  - PID, RSS, CPU%, elapsed time
  - Idle detection (CPU < 1% = `[IDLE]`)
  - Child process count and full process tree RAM
  - Warnings when ≥4 sessions are open
  - Tips to close idle sessions
- **Per-session breakdown in `claude-ram`** — Now shows individual session PID, RSS, CPU%, and elapsed time instead of just totals
- **Session count warning** — `claude-ram` warns when ≥3 sessions are open and suggests running `claude-sessions`

### Updated
- **New process patterns** across all three layers (shell, stop hook, proc-janitor):
  - `node.*claude-mem.*mcp-server` — claude-mem plugin MCP servers
  - `uv.*chroma-mcp` / `uvx.*chroma-mcp` / `python.*chroma-mcp` — uv/uvx-spawned chroma vector DB
  - `bun.*worker-service` — bun-based worker-service daemons
- **Stop hook** (`stop-cleanup-orphans.sh`) — Added cleanup rules for claude-mem MCP servers, uv/uvx chroma-mcp, and bun worker-service
- **proc-janitor config** (`config.toml`) — Added 5 new target patterns

## [0.1.0] - 2026-03-01

### Added
- Initial release: three-layer orphan process cleanup
- `claude-cleanup` — Kill orphan processes immediately
- `claude-ram` — Show RAM usage breakdown
- Stop hook for automatic cleanup on session end
- proc-janitor daemon config for continuous monitoring
- One-command installer (`install.sh`)
