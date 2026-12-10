## 1. Specification

- [x] 1.1 One ADDED requirement.

## 2. Implementation

- [x] 2.1 Red then green: abandoned unlanded and unrebuildable trees are logged in shadow and, promoted,
  archived (restorable from the archive alone) and reclaimed; a recent, held, live-sessioned, launchd-named,
  credential-bearing or oversized tree is kept; an archive failure keeps the tree and logs it.
- [x] 2.2 Mutants, each of which must turn a test red: holder, commit time, file idle, live session,
  launchd, credential, byte cap, archive failure ignored,
  recheck skipped, read-back skipped; once a day: stamp ignored, date ignored, blind pass stamped, skipped
  repository stamped.

## 3. Verification and delivery

- [ ] 3.1 Full shell suite, `bash -n`; read-only shadow run on the host.
- [ ] 3.2 Install by the repository's usual path (not done by the worker); five clean sweeps, then promote.
