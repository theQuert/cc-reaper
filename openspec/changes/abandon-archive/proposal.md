# Give KEEP(unlanded) and KEEP(unrebuildable) an expiry: archive, then reclaim

## Why

On 2026-12-10 the Mac mini's worktree root held 110 worktrees, 69 GB. The last session sweep ended
`removed=0 reclaimed=0.00 GB kept=105`. Across recent sweeps the keeps were KEEP(unlanded) 188,
KEEP(unrebuildable) 160, recent-session 41, deny-listed 40, recent-activity 23, active-session 17 and
session-unknown 3; 46 of the kept trees were `codex/*` branches with no remote, abandoned when Codex was
retired. "Unlanded" and "unrebuildable" had no expiry, so an abandoned tree was kept for ever as if it were
live work.

## What Changes

- **A new rule, `abandon-archive`.** A tree classified `KEEP(unlanded)` or `KEEP(unrebuildable=N)` becomes
  reclaimable when no process holds it, no live session maps to it (a week-wide transcript lookup was measured to keep
  none of 146 real trees that the commit time, file times and live-session check did not, at 120 to 160 s a
  tree, and was cut), nothing in it is newer than `CC_WJ_ABANDON_DAYS` (default 7: the last
  commit, every file, git's HEAD and index), and it is not deny-listed, held by a launchd job or an inbound
  link, or in a git operation. Open GitHub issue claims are not asked: that needs the network per tree, and a
  claim is held by a session the live-session check already reads.
- **Archive first.** Before the worktree is removed, `<CC_WJ_ARCHIVE_DIR>/<repo>/<tree>-<UTC>.<random>/` gets
  `commits.bundle` (commits no remote-tracking ref holds), `tracked.diff`, `untracked.tar`, `ignored.tar` (the
  entries the janitor counts as unrebuildable) and `MANIFEST.txt`, each read back; a row goes to `index.tsv`.
  A failure keeps the tree and logs `ARCHIVE-FAILED`. Credential-shaped names, nested repositories and an
  archive over `CC_WJ_ABANDON_ARCHIVE_MAX_BYTES` (default 1 GiB) keep the tree. The branch is never removed.
- **On probation.** Shadow by default: `WOULD-ARCHIVE-RECLAIM <path> reason=... idle_days=... archive_bytes=...`
  goes to the spot-check log. `abandon-archive` in `CC_WJ_PROMOTED_RULES` (or `CC_WJ_NEW_RULES_MODE=auto`) lets
  it decide; `CC_WJ_ABANDON_DAYS=0` turns it off.

## Impact

- `shell/worktree-janitor.sh`, `config/worktree-janitor.conf`, `docs/worktree-reclamation.md`, `CHANGELOG.md`,
  `tests/worktree-janitor-abandon-archive.sh`, `.github/workflows/tests.yml`.
- Rollback: remove `abandon-archive` from `CC_WJ_PROMOTED_RULES`, or set `CC_WJ_ABANDON_DAYS=0`. Archives stay.
