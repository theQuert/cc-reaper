## ADDED Requirements

### Requirement: An abandoned tree is archived, then reclaimed
The janitor SHALL treat a worktree classified `KEEP(unlanded)` or `KEEP(unrebuildable=N)` as reclaimable
when all of the following hold, asked again against fresh scans immediately before the removal: no process
holds it; no live session maps to it; no recent session within `CC_WJ_ABANDON_DAYS` (default 7) maps to it;
its last commit, its files and git's `HEAD` and `index` are older than that many days; it is not deny-listed;
no launchd job runs from it; no other worktree's `node_modules` link resolves into it; no git operation is in
progress. A session record that cannot be read SHALL keep the trees it could be about. Whether an open GitHub
issue claim names the branch SHALL NOT be asked.

Before removing it the janitor SHALL create `<CC_WJ_ARCHIVE_DIR>/<repository>/<tree>-<UTC>.<random>/` with
mode 700 holding `commits.bundle` (commits no remote-tracking ref holds), `tracked.diff`, `untracked.tar`,
`ignored.tar` and `MANIFEST.txt`, verify each (bundle verify, byte comparison, reverse-apply, extraction
compared file by file), append a row to `index.tsv` and only then remove the worktree. Any failure SHALL keep
the tree, log `ARCHIVE-FAILED` and remove the directory that attempt made; a completed archive SHALL NOT be deleted. A credential-shaped file, a nested repository, a name holding a newline or
an archive larger than `CC_WJ_ABANDON_ARCHIVE_MAX_BYTES` SHALL keep the tree. The branch SHALL NOT be removed.

The rule SHALL decide only when `abandon-archive` is in `CC_WJ_PROMOTED_RULES` or `CC_WJ_NEW_RULES_MODE` is
`auto`. Otherwise it SHALL change no decision and log `WOULD-ARCHIVE-RECLAIM <path> reason=... idle_days=...
archive_bytes=...`. `CC_WJ_ABANDON_DAYS=0` SHALL turn it off.

#### Scenario: An abandoned tree in shadow
- **WHEN** a tree kept as unlanded has had nothing in it newer than 7 days and the rule is not promoted
- **THEN** it stays `KEEP(unlanded)` and `WOULD-ARCHIVE-RECLAIM` is logged

#### Scenario: An abandoned tree, promoted
- **WHEN** the rule is promoted and `--apply` runs
- **THEN** the archive is made and verified, the worktree is removed and its branch remains
- **AND** the commits, the tracked diff, the untracked and the ignored files are restorable from the archive alone

#### Scenario: A tree something stirred in
- **WHEN** a process, a session within 7 days, a commit, a file or a deny-list name touches it
- **THEN** it is kept

#### Scenario: An archive that fails
- **WHEN** the archive directory cannot be created, or a copy does not read back
- **THEN** the tree is kept and `ARCHIVE-FAILED` is logged
