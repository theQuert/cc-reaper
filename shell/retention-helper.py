#!/usr/bin/env python3
"""Retention judgements disk-janitor.sh hands to Python (stima-api#7881).

disk-janitor.sh owns the knobs, the modes, the log and the byte report; this file holds the
four rules whose predicate is too long for shell and needs an exact answer:

  projects   ~/.claude/projects/<encoded cwd> directories whose worktree no longer exists
  evidence   ~/.codex/helmway-evidence/<dated dir> and ~/handoffs/i<N>* directories whose
             issue is CLOSED (handoffs also quiet for N days) and that hold no compiled program,
             plus ~/.codex/worktrees entries that are clean with every commit on a remote and
             ~/.codex/archived_sessions entries, both only when no process holds anything in
             them. What a reference file names stays. The rest moves to a holding area with a
             list of its files and is deleted there after --hold-days
  subagents  ~/.claude/projects/<project>/<session id>/subagents/* older than cleanupPeriodDays whose
             parent session is named and not protected, held by no process (stima-api#12756)
  devprocs   long-running dev servers (next dev, proxy.mjs, ...) in a merged or idle worktree
             whose Claude session is gone

Every rule is fail-closed: an input it cannot read keeps the item and says why. Removal is by
explicit path, and a symlink is never followed: a root that is a symlink is refused, and an
entry that is a symlink is never a candidate.

Output is line-oriented. `projects` prints `CAND<TAB>name` / `KEEP<TAB>name<TAB>reason` /
`ERR<TAB>text` and removes nothing (the shell measures and removes). `evidence` and `devprocs`
act themselves, because their candidates need a fresh read (a gh result, a pid's start time)
right before the action; they print one line per item and a last `SUMMARY` line.
"""

import argparse
import calendar
import errno
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.parse


def enc(name):
    """Claude Code's project-directory encoding of one path component or a whole path."""
    return re.sub(r"[^A-Za-z0-9]", "-", name)


def newest_within(path, seconds, now=None):
    """True when anything under `path` (itself included) was modified inside `seconds`.
    Walks without following symlinks; stops at the first recent file. A read error raises."""
    now = time.time() if now is None else now
    cutoff = now - seconds
    st = os.lstat(path)
    if st.st_mtime >= cutoff:
        return True
    if not stat.S_ISDIR(st.st_mode):
        return False        # a file or a symlink: only its own mtime counts
    errors = []
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False, onerror=errors.append):
        if errors:
            raise errors[0]
        for n in dirnames + filenames:
            if os.lstat(os.path.join(dirpath, n)).st_mtime >= cutoff:
                return True
    if errors:
        raise errors[0]
    return False


def disk_bytes(path):
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for n in dirnames + filenames:
            try:
                st = os.lstat(os.path.join(dirpath, n))
            except OSError:
                continue
            total += st.st_blocks * 512
    try:
        total += os.lstat(path).st_blocks * 512
    except OSError:
        pass
    return total


def want_uid():
    raw = os.environ.get("CC_DJ_RET_UID", "")
    return int(raw) if raw.isdigit() else os.getuid()


def trusted_stat(st):
    """A root is trusted only when we own it and neither group nor others can write it: anyone who
    can write a directory can rename an entry in it for a symlink between a listing and a removal."""
    return st.st_uid == want_uid() and (st.st_mode & 0o022) == 0


def real_root(root):
    """The canonical root, or None when it is missing, not a directory, itself a symlink, or not
    owned by us / writable by group or others."""
    if os.path.islink(root) or not os.path.isdir(root):
        return None
    if not trusted_stat(os.lstat(root)):
        return None
    return os.path.realpath(root)


def _open_parent(root, path):
    """(fd, leaf): a descriptor on the parent directory of `path` and the leaf's name, reached
    without following a symlink. The caller closes the descriptor. Raises OSError when it refuses."""
    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
        raise OSError("shutil.rmtree is not symlink-attack safe on this platform; refusing to remove")
    root = root.rstrip("/")
    if not path.startswith(root + "/"):
        raise OSError("not inside the root")
    parts = path[len(root) + 1:].split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise OSError("path has an empty, . or .. component")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        if not trusted_stat(os.fstat(fd)):
            raise OSError("root is not owned by us or is writable by group or others")
        for comp in parts[:-1]:
            nfd = os.open(comp, flags, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd, parts[-1]


def _rmtree_at(name, parent_fd):
    """Remove the directory `name` inside the open directory `parent_fd`, descriptor-relative all
    the way down: a symlink inside the tree is unlinked, never entered. shutil.rmtree takes
    dir_fd only from Python 3.11, and launchd runs this with /usr/bin/python3 (3.9)."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as it:
            entries = list(it)
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                _rmtree_at(e.name, fd)
            else:
                os.unlink(e.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def safe_rmtree(root, path):
    """Remove the directory tree `path` under `root` without ever following a symlink: the root is
    opened O_NOFOLLOW and its ownership and mode are checked on the descriptor, every component
    down to the parent is opened O_NOFOLLOW|O_DIRECTORY relative to the one before, and the leaf
    is removed the same way by _rmtree_at. A path swapped for a symlink after it was listed
    fails the open. Raises OSError (with the reason) when it refuses."""
    fd, leaf = _open_parent(root, path)
    try:
        st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            raise OSError("is a symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise OSError("is not a directory")
        _rmtree_at(leaf, fd)
    finally:
        os.close(fd)


def safe_unlink(root, path):
    """The same walk for one regular file: never a symlink, never a directory."""
    fd, leaf = _open_parent(root, path)
    try:
        if not stat.S_ISREG(os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode):
            raise OSError("is not a regular file")
        os.unlink(leaf, dir_fd=fd)
    finally:
        os.close(fd)


PROGRAM_MAGIC = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
HELD_NAME = re.compile(r"^(\d{8}T\d{6}Z)-(?:helmway|handoffs|worktrees|archived)-.")
HELD_LIST = ".files.tsv"
REF_SKIP_DIRS = (".git", "node_modules")
REF_CHUNK = 4 * 1024 * 1024


def files_under(path):
    """(relative path, lstat) of every entry that is not a directory, without following a symlink.
    A read error raises."""
    def stop(e):
        raise e
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False, onerror=stop):
        for n in sorted(filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]):
            full = os.path.join(dirpath, n)
            yield os.path.relpath(full, path), os.lstat(full)


def program_in(path):
    """The relative path of one compiled, executable file under `path`, or None."""
    for rel, st in files_under(path):
        if stat.S_ISREG(st.st_mode) and st.st_mode & 0o111:
            with open(os.path.join(path, rel), "rb") as f:
                if f.read(4) in PROGRAM_MAGIC:
                    return rel
    return None


def references(paths, refs, deadline):
    """{path: file} for each of `paths` that a file under `refs` names as <parent>/<name>, plain, with
    backslashes, or percent-encoded, or that a symlink there leads to. The paths themselves are not
    read, so none keeps itself or another. Every file is read whole and a symlinked directory once;
    a missing reference, an error or a spent budget raises."""
    def stop(e):
        if e.errno != errno.ENOENT:
            raise e
    paths, forms = set(paths), {}       # {parent: {a way to write the name: [path]}}
    for p in paths:
        parent, name = p.split("/")[-2:]
        for form in {name, re.sub(r"([^\w./-])", r"\\\1", name), urllib.parse.quote(name)}:
            forms.setdefault(os.fsencode(parent + "/"), {}).setdefault(os.fsencode(form), []).append(p)
    if not forms:
        return {}
    patterns = [(re.compile(re.escape(parent) + b"(" + b"|".join(re.escape(w) for w in sorted(names, key=len, reverse=True))
                            + b")(?![A-Za-z0-9_-])"), names) for parent, names in forms.items()]
    overlap = max(len(parent) + len(w) for parent, names in forms.items() for w in names) + 1
    found, seen = {}, set()

    def spend():
        if time.time() >= deadline:
            raise OSError("time budget spent")

    def scan(h, f):
        tail, more = b"", h.read(REF_CHUNK)
        while tail or more:
            spend()
            chunk, more = more, h.read(REF_CHUNK)
            text = tail + chunk
            tail = text[-overlap:] if more else b""
            for pattern, names in patterns:
                for m in pattern.finditer(text):
                    if m.end() < len(text) or not more:     # at the edge the name may go on in the next chunk
                        for p in names[m.group(1)]:
                            found.setdefault(p, f)

    def read(f):
        spend()
        try:
            if os.path.islink(f):
                scan(io.BytesIO(os.fsencode("%s\n%s\n" % (os.readlink(f), os.path.realpath(f)))), f)
            if f not in paths and stat.S_ISREG(os.stat(f).st_mode):
                with open(f, "rb") as h:
                    scan(h, f)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ELOOP):      # gone, or a link to nothing: it names nothing
                raise

    def walk(top):
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False, onerror=stop):
            real = os.path.realpath(dirpath)
            if real in seen or real in paths:
                dirnames[:] = []
                continue
            seen.add(real)
            dirnames[:] = [d for d in dirnames if d not in REF_SKIP_DIRS]
            for n in filenames:
                read(os.path.join(dirpath, n))
            for d in dirnames:
                if os.path.islink(os.path.join(dirpath, d)):
                    read(os.path.join(dirpath, d))
                    walk(os.path.realpath(os.path.join(dirpath, d)))

    for ref in refs:
        if not os.path.isdir(ref) and not os.path.isfile(ref):
            raise OSError("no file or directory %s" % ref)
        read(ref)
        if os.path.isdir(ref):
            walk(os.path.realpath(ref))
    return found


def holding_area(path, roots):
    """The canonical holding area, created when missing. Raises OSError when it cannot be trusted or
    lies inside a root this rule cleans."""
    real = os.path.realpath(path)
    if any(real == r or real.startswith(r + "/") for r in roots):
        raise OSError("it lies inside a root this rule cleans")
    os.makedirs(path, mode=0o700, exist_ok=True)
    if real_root(path) != real:
        raise OSError("it is a symlink, or not owned by us / writable by others")
    return real


def hold(root, path, area, kind, why):
    """Move `path` into the holding area beside a list of its files, and return the new path. The move
    is one rename between two open directories: it follows no symlink and never copies, so an area
    on another filesystem fails and the original stays."""
    name = "%s-%s-%s" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), kind, os.path.basename(path))
    target, listing = os.path.join(area, name), os.path.join(area, name + HELD_LIST)
    if os.path.lexists(target):
        raise OSError("%s exists" % target)
    lfd = os.open(listing, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(lfd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write("# from\t%s\n# why\t%s\n" % (path, why))
            for rel, st in ([(os.path.basename(path), os.lstat(path))] if os.path.isfile(path) else files_under(path)):
                f.write("%s\t%d\t%d\n" % (rel if rel.isprintable() else ascii(rel), st.st_size, st.st_mtime))
            f.flush()
            os.fsync(f.fileno())
        fd, leaf = _open_parent(root, path)
        try:
            afd = os.open(area, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not trusted_stat(os.fstat(afd)):
                    raise OSError("the holding area is not owned by us, or others can write it")
                mode = os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise OSError("is neither a directory nor a regular file")
                os.rename(leaf, name, src_dir_fd=fd, dst_dir_fd=afd)
            finally:
                os.close(afd)
        finally:
            os.close(fd)
    except BaseException:
        os.unlink(listing)
        raise
    return target


def expired(area, days):
    """Entries of the holding area whose name says they came in more than `days` days ago. The file
    lists, symlinks and every name without a readable date stay."""
    out = []
    for n in sorted(os.listdir(area)):
        p = os.path.join(area, n)
        m = HELD_NAME.match(n)
        if not m or n.endswith(HELD_LIST) or os.path.islink(p):
            continue
        try:
            since = calendar.timegm(time.strptime(m.group(1), "%Y%m%dT%H%M%SZ"))
        except ValueError:
            continue
        if time.time() - since > days * 86400:
            out.append(p)
    return out


def prune_empty_parents(root, path):
    """rmdir every directory between `path` and the root that is now empty, nearest first, each by
    name inside its parent's descriptor (the walk of _open_parent): a component swapped for a
    symlink fails the open, and rmdir never follows a symlink leaf. Stops at the first that stays."""
    root = root.rstrip("/")
    d = os.path.dirname(path)
    while d.startswith(root + "/"):
        try:
            fd, leaf = _open_parent(root, d)
        except OSError:
            return
        try:
            os.rmdir(leaf, dir_fd=fd)
        except OSError:
            return
        finally:
            os.close(fd)
        d = os.path.dirname(d)


def cmd_remove(a):
    """Remove each directory tree (--kind d) or regular file (--kind f, with the directories the
    removal emptied) in the NUL-separated list under the verified root, by explicit path, within the
    time budget. One line per path: REMOVED or REFUSED with the reason."""
    root = real_root(a.root)
    if root is None:
        print("ERR\troot %s is missing, a symlink, or not owned by us / writable by others" % a.root)
        return 0
    deadline = time.time() + a.seconds
    with open(a.list, "rb") as f:
        paths = [p.decode("utf-8", "surrogateescape") for p in f.read().split(b"\0") if p]
    for p in paths:
        if time.time() >= deadline:
            print("ERR\ttime budget spent; the rest waits for the next run")
            break
        try:
            (safe_unlink if a.kind == "f" else safe_rmtree)(root, p)
            print("REMOVED\t%s" % p)
            if a.kind == "f":
                prune_empty_parents(root, p)
        except OSError as e:
            print("REFUSED\t%s\t%s" % (p, e))
    return 0


def inside(root, path):
    return os.path.realpath(path).startswith(root.rstrip("/") + "/")


# ------------------------------------------------------------------ projects

def resolve_prefix(rem, node="/", budget=None):
    """Existing directories whose encoded absolute path is `rem` (a string starting with '-',
    the encoded root slash). Backtracks, because '-' stands for '/', '.', '-' and '_' alike."""
    budget = budget if budget is not None else [20000]
    if rem == "":
        return [node]
    if not rem.startswith("-"):
        return []
    rest = rem[1:]
    found = []
    budget[0] -= 1
    if budget[0] < 0:
        raise OSError("resolve budget spent")
    for entry in os.listdir(node):
        e = enc(entry)
        if rest == e or rest.startswith(e + "-"):
            child = os.path.join(node, entry)
            if os.path.isdir(child):
                found += resolve_prefix(rest[len(e):], child, budget)
    return found


def project_verdict(name, match, days, projects_root):
    """(verdict, reason): CAND when the worktree the encoded name points at is gone and the
    directory is quiet; KEEP otherwise, with the reason. Only names holding `match` are judged."""
    if match not in name:
        return "SKIP", "not a worktree-named project"
    pos = [m.start() for m in re.finditer(re.escape(match), name)]
    resolved_any = False
    for p in pos:
        # parent = everything up to and including the 'worktrees' word, leaf = what follows.
        parent_enc = name[:p + len(match.rstrip("-"))]
        leaf = name[p + len(match):]
        if leaf == "":
            continue
        try:
            parents = resolve_prefix(parent_enc)
        except OSError as e:
            return "KEEP", "cannot resolve the parent path (%s)" % e
        for parent in parents:
            if not os.path.basename(parent).endswith("worktrees"):
                continue
            resolved_any = True
            try:
                entries = os.listdir(parent)
            except OSError as e:
                return "KEEP", "cannot read %s (%s)" % (parent, e)
            for entry in entries:
                e = enc(entry)
                if leaf == e or leaf.startswith(e + "-"):
                    return "KEEP", "worktree %s exists" % os.path.join(parent, entry)
    if not resolved_any:
        return "KEEP", "no existing worktrees directory encodes the parent path"
    d = os.path.join(projects_root, name)
    try:
        if newest_within(d, days * 86400):
            return "KEEP", "a file under it changed within %s days" % days
    except OSError as e:
        return "KEEP", "cannot read it (%s)" % e
    return "CAND", "worktree gone, quiet for %s+ days" % days


def cmd_projects(a):
    root = real_root(a.root)
    if root is None:
        print("ERR\tprojects root %s is missing, not a directory, or a symlink" % a.root)
        return 0
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.islink(p) or not os.path.isdir(p):
            continue
        verdict, reason = project_verdict(name, a.match, a.days, root)
        if verdict == "SKIP":
            continue
        print("%s\t%s\t%s" % (verdict, name, reason))
    return 0


# ------------------------------------------------------------------ evidence

# An issue is named `i<N>`, `issue-<N>` or `#<N>`; inside an evidence directory also by a bare
# `<N>-<letter>...` entry (the real layout is `<date>-<kind>/<N>-<slug>/`): no leading zero, a hyphen
# and a letter, so `0930.log` and `001.png` name nothing. Any other entry that begins with a bare
# number (`7881.md`, `404.html`, `404/`, `6126-other.md`) can only keep a directory (it may name an
# open issue); it never makes one removable. A number that begins a date, a year followed by a
# separator and a month (`2026-11`, `2026_11`, `2026.11`, also after i/issue-/#), is not one. A bare
# year (1900 to 2099: `2026-Q4-review/`) is never the evidence that removes; like any bare number it
# still keeps the directory while an issue of that number is open.
_NOT_DATE = r"(?!(?:19|20)\d{2}[-_.](?:0[1-9]|1[0-2])(?!\d))"
_NUM = _NOT_DATE + r"(\d{3,6})(?![0-9A-Za-z])"
_NOT_YEAR = r"(?!(?:19|20)\d{2}(?!\d))"
ENTRY_ISSUE = re.compile(r"^(?:i|issue-?|#)" + _NUM)
BARE_ISSUE = re.compile(r"^" + _NOT_YEAR + r"([1-9]\d{2,5})-[A-Za-z]")
WEAK_ISSUE = re.compile(r"^" + _NOT_DATE + r"([1-9]\d{2,5})(?![0-9A-Za-z])")
NAME_ISSUE = re.compile(r"(?:^|[-_.])(?:i|issue-?|#)" + _NUM)
MANIFEST_ISSUE = re.compile(r'stima-api#(\d{3,6})|"issue(?:_number)?"\s*:\s*(\d{3,6})')
SQLITE_NAME = re.compile(r"\.sqlite3?(?:-wal|-shm|-journal)?$", re.I)
ROOT_KINDS = ("helmway", "handoffs", "worktrees", "archived")


def issues_of(kind, path):
    """(found, weak): the issue numbers a directory names. `found` is evidence that may remove it:
    handoffs by `i<N>` in the name; helmway-evidence by `i<N>`/`issue-<N>`/`#<N>` in the name, by a
    top-level entry named that way or a bare `<N>-<letter>` DIRECTORY, or by a top-level manifest file
    naming `stima-api#N`. `weak` are the other entries that begin with a bare number: they can keep
    the directory (an open issue) but never supply the evidence that removes it."""
    base = os.path.basename(path)
    found = set()
    weak = set()
    m = re.match(r"^i(\d+)(?![0-9])", base) if kind == "handoffs" else None
    if m:
        found.add(int(m.group(1)))
    if kind == "helmway":
        found |= {int(x) for x in NAME_ISSUE.findall(base)}
        for entry in os.listdir(path):
            m = ENTRY_ISSUE.match(entry)
            if m:
                found.add(int(m.group(1)))
            else:
                full = os.path.join(path, entry)
                m = BARE_ISSUE.match(entry)
                if m and os.path.isdir(full) and not os.path.islink(full):
                    found.add(int(m.group(1)))
                else:
                    m = WEAK_ISSUE.match(entry)
                    if m:
                        weak.add(int(m.group(1)))
            if entry.lower().startswith("manifest") and os.path.isfile(os.path.join(path, entry)) \
                    and not os.path.islink(os.path.join(path, entry)):
                with open(os.path.join(path, entry), "rb") as f:
                    text = f.read(65536).decode("utf-8", "replace")
                for g in MANIFEST_ISSUE.findall(text):
                    found.add(int(g[0] or g[1]))
    return found, weak


def closed_issues(repo, gh, limit):
    """One batched read for the whole run: the numbers of every closed issue, or None."""
    try:
        out = subprocess.run(
            [gh, "issue", "list", "--repo", repo, "--state", "closed", "--json", "number",
             "--limit", str(limit), "--jq", ".[].number"],
            capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    nums = set()
    for line in out.stdout.split():
        if line.isdigit():
            nums.add(int(line))
    return nums


def held_paths(prefixes):
    """Every open file and working directory of every process that lies under one of `prefixes`,
    from ONE system-wide lsof; None when lsof cannot report (then nothing is judged unheld)."""
    exe = os.environ.get("CC_DJ_RET_LSOF", "lsof")
    try:
        out = subprocess.run([exe, "-nP", "-b", "-w", "-Fn"], capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        return None
    names = [ln[1:] for ln in out.stdout.splitlines() if ln.startswith("n/")]
    if not names:
        return None
    pre = [p.rstrip("/") + "/" for p in prefixes]
    return [n for n in names if any((n + "/").startswith(p) for p in pre)]


def is_held(path, held):
    return any(h == path or h.startswith(path + "/") for h in held)


def git_ro(cwd, *args):
    """git that cannot run a repository's configured commands or write its index."""
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", cwd] + list(args)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    return out.returncode, out.stdout.strip()


def codex_worktree_verdict(top):
    """(True, reason) when every git worktree under `top` (itself, or one level down: codex keeps
    <id>/<repo>) is clean and has no commit outside the remotes; (False, why) otherwise."""
    if os.path.lexists(os.path.join(top, ".git")):
        found = [top]
        for n in sorted(os.listdir(top)):       # a repository nested in a child, ignored by the outer one
            d = os.path.join(top, n)
            if not os.path.islink(d) and os.path.isdir(d) and os.path.lexists(os.path.join(d, ".git")):
                found.append(d)
    else:
        found = []
        for n in sorted(os.listdir(top)):
            d = os.path.join(top, n)
            if os.path.islink(d) or not os.path.isdir(d) or not os.path.lexists(os.path.join(d, ".git")):
                return False, "%s is not a git worktree" % d
            found.append(d)
    if not found:
        return False, "holds no git worktree"
    heads = []
    for d in found:
        g = os.path.join(d, ".git")
        if os.path.islink(g):
            return False, ".git in %s is a symlink" % d
        for sub in ("worktrees", "modules"):
            inner = os.path.join(g, sub)
            if os.path.isdir(g) and os.path.isdir(inner) and os.listdir(inner):
                return False, "%s has linked worktrees or submodules (.git/%s), which are not judged here" % (d, sub)
        rc, out = git_ro(d, "status", "--porcelain", "-unormal")
        if rc != 0:
            return False, "git status failed in %s" % d
        if out:
            return False, "uncommitted changes in %s" % d
        if os.path.isdir(g):
            # A full clone owns its branches and its stash: every ref must be on a remote.
            rc, out = git_ro(d, "rev-list", "--count", "--all", "--not", "--remotes")
            rc2, stash = git_ro(d, "stash", "list")
            if rc2 != 0 or stash:
                return False, "%s has a stash or it cannot be read" % d
        else:
            rc, out = git_ro(d, "rev-list", "--count", "HEAD", "--not", "--remotes")
        if rc != 0 or not out.isdigit():
            return False, "cannot count the commits outside the remotes in %s" % d
        if int(out) != 0:
            return False, "%s commits in %s are on no remote" % (out, d)
        rc, out = git_ro(d, "rev-parse", "HEAD")
        if rc != 0:
            return False, "cannot read HEAD in %s" % d
        heads.append("%s at %s" % (os.path.basename(d), out))
    return True, "clean, every commit is on a remote (%s)" % ", ".join(heads)


def codex_archived_verdict(p):
    """An archived session goes unless it is, or holds, an sqlite database."""
    if SQLITE_NAME.search(os.path.basename(p)):
        return False, "is an sqlite database"
    if os.path.isdir(p):
        for _, dn, fn in os.walk(p, followlinks=False):
            if any(SQLITE_NAME.search(n) for n in dn + fn):
                return False, "holds an sqlite database"
    return True, "archived session"


def cmd_evidence(a):
    """Evidence and codex leftovers, one rule: handoffs `i<N>` and helmway-evidence directories whose
    issue is closed (handoffs also quiet for --days, helmway-evidence for --codex-days, 0 = no age)
    and that hold no program, plus ~/.codex/worktrees entries that are clean with every commit on a
    remote, and ~/.codex/archived_sessions entries (never an sqlite file); the last two only when
    no process holds anything in them. What a reference names stays. The rest moves to the
    holding area, and what has been there for --hold-days is deleted: nothing is deleted from its own
    place. Prints one line per entry and a SUMMARY."""
    apply = a.mode == "apply"
    deadline = time.time() + a.seconds
    roots = []
    for spec in a.root:
        kind, _, path = spec.partition(":")
        if kind not in ROOT_KINDS:
            print("ERR\tunknown root kind %s" % kind)
            continue
        if not os.path.lexists(path):
            continue                      # nothing there, nothing to clean
        r = real_root(path)
        if r is None:
            print("ERR\tevidence root %s is not a directory, a symlink, or not owned by us / writable by others; skipped" % path)
            continue
        roots.append((kind, r))

    def days_of(kind):
        return a.codex_days if kind in ("helmway", "worktrees", "archived") else a.days

    def young(kind, p):
        """Why an entry is too recent to go (its newest mtime inside is within the age), or None."""
        ds = days_of(kind)
        if ds > 0 and newest_within(p, ds * 86400):
            return "newest file inside is younger than %s days" % ds
        return None

    def aged(kind, why):
        ds = days_of(kind)
        return why + (", quiet for %s+ days" % ds if ds > 0 else "")

    # First pass: what could matter, so gh and lsof are asked only when needed.
    old = []        # (kind, root, p, issue numbers)
    units = []      # (kind, root, p, reason) codex worktrees / archived sessions that pass their own test
    for kind, root in roots:
        try:
            names = sorted(os.listdir(root))
        except OSError as e:
            print("ERR\tcannot list %s (%s)" % (root, e))
            continue
        for n in names:
            p = os.path.join(root, n)
            if os.path.islink(p):
                continue
            if not n.isprintable() or n.endswith(HELD_LIST):
                print("KEEP\t%s\t0\tits name cannot be written in a list" % ascii(p))
                continue
            if kind == "archived":
                if not (os.path.isdir(p) or os.path.isfile(p)):
                    continue
                try:
                    ok, why = codex_archived_verdict(p)
                    young_why = young(kind, p) if ok else None
                except OSError as e:
                    ok, why, young_why = False, "cannot judge it (%s)" % e, None
                if young_why:
                    ok, why = False, young_why
                (units.append((kind, root, p, aged(kind, why))) if ok else print("KEEP\t%s\t0\t%s" % (p, why)))
                continue
            if not os.path.isdir(p):
                continue
            if kind == "worktrees":
                try:
                    young_why = young(kind, p)
                    ok, why = (False, young_why) if young_why else codex_worktree_verdict(p)
                except (OSError, subprocess.SubprocessError) as e:
                    ok, why = False, "cannot judge it (%s)" % e
                (units.append((kind, root, p, aged(kind, why))) if ok else print("KEEP\t%s\t0\t%s" % (p, why)))
                continue
            if kind == "handoffs" and not re.match(r"^i\d+", n):
                continue
            try:
                if days_of(kind) > 0 and newest_within(p, days_of(kind) * 86400):
                    continue
                strong, weak = issues_of(kind, p)
                nums = strong | weak
            except OSError as e:
                print("KEEP\t%s\t0\tcannot read it (%s)" % (p, e))
                continue
            old.append((kind, root, p, nums, strong))
    closed = None
    if any(nums for _, _, _, nums, _ in old):
        closed = closed_issues(a.repo, a.gh, a.limit)
        if closed is None:
            print("ERR\tgh issue list failed; no directory is judged closed this run")
    cands = []      # (kind, root, p, label)
    for kind, root, p, nums, strong in old:
        if not strong:
            print("KEEP\t%s\t0\tnames no issue%s" % (p, " that proves it closed" if nums else ""))
            continue
        if closed is None:
            print("KEEP\t%s\t0\tissue state unknown (%s)" % (p, ",".join("#%d" % n for n in sorted(nums))))
            continue
        still = sorted(n for n in nums if n not in closed)
        if still:
            print("KEEP\t%s\t0\tissue not closed (%s)" % (p, ",".join("#%d" % n for n in still)))
            continue
        ds = days_of(kind)
        try:
            program = program_in(p)
        except OSError as e:
            print("KEEP\t%s\t0\tcannot look for programs in it (%s)" % (p, e))
            continue
        if program:
            print("KEEP\t%s\t%d\tholds a program (%s)" % (p, disk_bytes(p), program))
            continue
        cands.append((kind, root, p, "closed %s%s" % (",".join("#%d" % n for n in sorted(nums)),
                                                   ", quiet for %s+ days" % ds if ds > 0 else "")))
    try:
        named, unread = references([e[2] for e in cands + units], a.ref, deadline), None
    except OSError as e:
        named, unread = {}, e
        print("ERR\tcannot read every reference (%s); every entry is kept" % e)
    for group in (cands, units):
        for e in list(group):
            if unread or e[2] in named:
                group.remove(e)
                print("KEEP\t%s\t%d\t%s" % (e[2], disk_bytes(e[2]), "cannot read every reference (%s)" % unread if unread
                                           else "named in %s" % named[e[2]]))
    if units:
        held = held_paths([r for _, r, _, _ in units])      # taken after the slow work
        for kind, root, p, why in units:
            if held is None:
                print("KEEP\t%s\t0\tlsof cannot report open files; kept" % p)
            elif is_held(p, held):
                print("KEEP\t%s\t0\theld open by a process" % p)
            else:
                cands.append((kind, root, p, why))
    cand = total = removed = held_n = 0
    area = None
    if apply or os.path.isdir(a.hold):
        try:
            area = holding_area(a.hold, [r for _, r in roots])
        except OSError as e:
            print("ERR\tholding area %s cannot be used (%s); nothing is moved or deleted there" % (a.hold, e))
    for p in expired(area, a.hold_days) if area else []:
        b, why = disk_bytes(p), "in the holding area for more than %d days" % a.hold_days
        cand += 1
        total += b
        if not apply:
            print("WOULD-REMOVE\t%s\t%d\t%s" % (p, b, why))
            continue
        try:
            (safe_rmtree if os.path.isdir(p) else safe_unlink)(area, p)
            removed += 1
            print("REMOVED\t%s\t%d\t%s" % (p, b, why))
        except OSError as e:
            print("ERR\tremoving %s failed (%s)" % (p, e))
    for kind, root, p, label in cands:
        if apply and area is None:
            print("KEEP\t%s\t0\tno holding area" % p)
            continue
        b = disk_bytes(p)
        cand += 1
        total += b
        if not apply:
            print("WOULD-REMOVE\t%s\t%d\t%s" % (p, b, label))
            continue
        # A fresh look right before removing: the entry may have changed since it was listed.
        try:
            ds = days_of(kind)
            changed = False
            if kind == "worktrees":
                changed = not codex_worktree_verdict(p)[0]
            elif kind == "archived":
                changed = not codex_archived_verdict(p)[0]
            else:
                changed = program_in(p) is not None
            changed = changed or (ds > 0 and newest_within(p, ds * 86400))
            if changed or not inside(root, p) or os.path.islink(p):
                print("KEEP\t%s\t0\tchanged since it was listed" % p)
                continue
            target = hold(root, p, area, kind, label)
            held_n += 1
            print("HELD\t%s\t%d\t%s, now %s" % (p, b, label, target))
        except (OSError, subprocess.SubprocessError) as e:
            print("ERR\tremoving %s failed (%s)" % (p, e))
    print("SUMMARY\tcandidates=%d bytes=%d removed=%d held=%d" % (cand, total, removed, held_n))
    return 0


# ------------------------------------------------------------------ devprocs

def is_agent(cmd):
    """A claude or codex process, judged by its executable (or the script node runs), never by
    a substring of its arguments."""
    t = cmd.split()
    if not t:
        return False
    if os.path.basename(t[0]) in ("node", "bun") and len(t) > 1:
        t = t[1:]
    return os.path.basename(t[0]) in ("claude", "codex")


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
IDLE_SKIP = {"node_modules", ".next", ".git", ".turbo", ".cache"}


def parse_etime(s):
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = [int(x) for x in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def process_table():
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,etime=,command="],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0 or not out.stdout.strip():
        raise OSError("ps cannot list processes")
    rows = {}
    for line in out.stdout.splitlines():
        t = line.split(None, 8)
        if len(t) < 9 or not t[0].isdigit() or not t[1].isdigit():
            continue
        try:
            age = parse_etime(t[7])
        except ValueError:
            continue
        rows[int(t[0])] = {"pid": int(t[0]), "ppid": int(t[1]), "start": " ".join(t[2:7]),
                           "age": age, "cmd": t[8]}
    return rows


def lstart_of(pid):
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=20)
    return " ".join(out.stdout.split()) if out.returncode == 0 else None


def cwd_of(pid):
    try:
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn", "-p", str(pid)],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.stdout.splitlines():
        if line.startswith("n/"):
            return line[1:]
    return None


def git(cwd, *args):
    out = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True, timeout=60)
    return out.returncode, out.stdout.strip()


def worktree_state(cwd, idle_days, base):
    """(toplevel or None, 'merged'/'idle'/'active'/reason). Linked worktrees only."""
    rc, top = git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not top:
        return None, "cwd is not in a git worktree"
    rc1, gd = git(top, "rev-parse", "--path-format=absolute", "--git-dir")
    rc2, cd = git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc1 != 0 or rc2 != 0 or os.path.realpath(gd) == os.path.realpath(cd):
        return None, "cwd is a primary checkout or unreadable"
    rc, _ = git(top, "merge-base", "--is-ancestor", "HEAD", base)
    if rc == 0:
        return top, "merged"
    try:
        # Only the worktree's own files count: a running dev server writes its own cache.
        newest = 0.0
        cutoff = time.time() - idle_days * 86400
        recent = False
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            dirnames[:] = [d for d in dirnames if d not in IDLE_SKIP]
            for n in filenames:
                try:
                    m = os.lstat(os.path.join(dirpath, n)).st_mtime
                except OSError:
                    continue
                newest = max(newest, m)
                if m >= cutoff:
                    recent = True
                    break
            if recent:
                break
    except OSError as e:
        return top, "unreadable (%s)" % e
    return top, "active" if recent else "idle"


def live_sessions(sessions_dir):
    """(records, ids, error). records: cwd of every session record whose pid is alive."""
    cwds, ids = [], set()
    if not os.path.isdir(sessions_dir):
        return None, None, "session directory %s unreadable" % sessions_dir
    try:
        names = os.listdir(sessions_dir)
    except OSError as e:
        return None, None, "session directory unreadable (%s)" % e
    for n in names:
        if not re.match(r"^\d+\.json$", n):
            continue
        try:
            with open(os.path.join(sessions_dir, n)) as f:
                rec = json.load(f)
            pid = int(rec["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None, None, "session record %s unreadable" % n
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        if rec.get("cwd"):
            cwds.append(os.path.realpath(rec["cwd"]))
        if rec.get("sessionId"):
            ids.add(rec["sessionId"])
    return cwds, ids, None


def owner_verdict(row, rows, top, cwds, ids, serr):
    """('dead'|'alive:<why>'|'unknown:<why>')."""
    if serr:
        return "unknown:" + serr
    seen, cur = set(), row["ppid"]
    while cur > 1 and cur not in seen:
        seen.add(cur)
        p = rows.get(cur)
        if p is None:
            return "unknown:ancestor %d not in the process table" % cur
        if is_agent(p["cmd"]):
            return "alive:ancestor pid %d is a claude/codex process" % cur
        cur = p["ppid"]
    real = os.path.realpath(top)
    for c in cwds:
        if c == real or c.startswith(real + "/"):
            return "alive:a live session works in %s" % real
    hit = [u for u in UUID.findall(row["cmd"]) if u in ids]
    if hit:
        return "alive:its command line names live session %s" % hit[0]
    return "dead"


# Processes no cc-reaper path signals, nor any process descended from one: CC_NEVER_KILL_PIDS,
# separated by spaces or commas; unset, the host's default list applies; empty protects no pid.
# The same rule and default as dev-server-reaper.py and _cc_reaper_never_kill in the shell scripts.
NEVER_KILL_DEFAULT = "70987 4565"


def never_kill(pid, rows):
    raw = os.environ.get("CC_NEVER_KILL_PIDS")
    raw = NEVER_KILL_DEFAULT if raw is None else raw
    keep = {int(t) for t in re.split(r"[^0-9]+", raw) if t}
    if not keep:
        return False
    p = pid
    for _ in range(512):
        if p in keep:
            return True
        if p <= 1 or p not in rows:
            return False
        p = rows[p]["ppid"]
    return False


def cmd_devprocs(a):
    apply = a.mode == "apply"
    pat = re.compile(a.match)
    try:
        rows = process_table()
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        print("ERR\tprocess table unreadable (%s); nothing judged" % e)
        print("SUMMARY\tcandidates=0 stopped=0")
        return 0
    cwds, ids, serr = live_sessions(a.sessions_dir)
    me = {os.getpid()}
    cur = os.getppid()
    while cur > 1 and cur in rows and cur not in me:
        me.add(cur)
        cur = rows[cur]["ppid"]
    n = stopped = 0
    stop = []
    for pid in sorted(rows):
        row = rows[pid]
        if pid in me or not pat.search(row["cmd"][:300]):
            continue
        head = row["cmd"][:90]
        if never_kill(pid, rows):
            print("KEEP\t%d\tage=%.1fd\t%s\ton CC_NEVER_KILL_PIDS or descended from it" % (pid, row["age"] / 86400, head))
            continue
        if row["age"] < a.min_age_hours * 3600:
            print("KEEP\t%d\tage=%.1fd\t%s\tyounger than %sh" % (pid, row["age"] / 86400, head, a.min_age_hours))
            continue
        cwd = cwd_of(pid)
        if not cwd:
            print("KEEP\t%d\tage=%.1fd\t%s\tcwd unreadable" % (pid, row["age"] / 86400, head))
            continue
        top, state = worktree_state(cwd, a.idle_days, a.base)
        if top is None or state not in ("merged", "idle"):
            print("KEEP\t%d\tage=%.1fd\t%s\tcwd=%s worktree=%s" % (pid, row["age"] / 86400, head, cwd, state))
            continue
        owner = owner_verdict(row, rows, top, cwds, ids, serr)
        line = "pid=%d age=%.1fd cwd=%s worktree=%s owner=%s cmd=%s" % (
            pid, row["age"] / 86400, cwd, state, owner, head)
        if owner != "dead":
            print("KEEP\t%d\tage=%.1fd\t%s\t%s" % (pid, row["age"] / 86400, head, line))
            continue
        n += 1
        if not apply:
            print("WOULD-STOP\t%d\t%s" % (pid, line))
            continue
        stop.append((pid, row["start"], line))
    for pid, start, line in stop:
        if lstart_of(pid) != start:
            print("KEEP\t%d\tstart time changed since the scan\t%s" % (pid, line))
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            print("STOPPED\t%d\t%s" % (pid, line))
            stopped += 1
            continue
        except OSError as e:
            print("ERR\tSIGTERM %d failed (%s)" % (pid, e))
            continue
        deadline = time.time() + a.grace
        while time.time() < deadline and lstart_of(pid) == start:
            time.sleep(0.2)
        if lstart_of(pid) == start:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        print("STOPPED\t%d\t%s" % (pid, line))
        stopped += 1
    print("SUMMARY\tcandidates=%d stopped=%d" % (n, stopped))
    return 0


# ------------------------------------------------------------------ subagent transcripts

# stima-api#12756. Claude Code keeps `<project>/<session id>/subagents/agent-<id>.jsonl` and an
# `agent-<id>.meta.json` beside it for as long as the parent session lives; its own sweep keys on the
# parent, so a long-lived session keeps every subagent transcript it ever spawned. A file here goes when
# the whole agent (its jsonl and sidecars) has an mtime older than the `cleanupPeriodDays` of the settings
# file (absent, unreadable or not a whole number of days, 1 or more: nothing goes), its parent session has a
# name, and no name the parent ever had is protected (the registry, job records and name map, then every
# title record in the parent's own transcript: a session renamed away from AnyFast still counts). A name
# nothing establishes keeps. The mtime is read again on the directory descriptor right before the unlink,
# so an agent that was resumed since the listing keeps its file. Only a regular file directly in
# `<root>/<project>/<session id>/subagents/` is ever listed (no symlink entered) or unlinked
# (descriptor-relative, O_NOFOLLOW); no directory is removed.

SUBAGENT_DIR = "subagents"
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _sibling(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name[:-3].replace("-", "_"),
                                                  os.path.join(os.path.dirname(os.path.realpath(__file__)), name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cleanup_period_days(settings):
    """cleanupPeriodDays of the settings file when it is a whole number of days, 1 or more; else None."""
    try:
        with open(settings, "rb") as f:
            value = json.loads(f.read(1 << 20)).get("cleanupPeriodDays")
    except (OSError, ValueError, AttributeError):
        return None
    return value if type(value) is int and value >= 1 else None


def _scan(path):
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def subagent_groups(root):
    """{(project, session id): {agent stem: [entries]}} for the files directly in
    <root>/<project>/<session id>/subagents/, no symlink entered."""
    found = {}
    for proj in _scan(root):
        if not proj.is_dir(follow_symlinks=False):
            continue
        for sess in _scan(proj.path):
            if not sess.is_dir(follow_symlinks=False) or SESSION_ID.match(sess.name) is None:
                continue
            for sub in _scan(sess.path):
                if sub.name != SUBAGENT_DIR or not sub.is_dir(follow_symlinks=False):
                    continue
                for f in _scan(sub.path):
                    found.setdefault((proj.name, sess.name), {}).setdefault(f.name.split(".")[0], []).append(f)
    return found


def parent_name(dsr, names, root, sid, deadline):
    """("protected", name) | ("named", name) | ("unknown", why). Any protected name in the registry, the job
    records or the map, or in a title record of the parent's transcript, protects; the transcript is always
    read, whatever the registry says now."""
    protected = names.protected([sid])
    if protected:
        return "protected", protected
    named = (names.names(sid) or [""])[0]
    for proj in _scan(root):
        path = os.path.join(proj.path, sid + ".jsonl")
        if not os.path.lexists(path):
            continue
        if os.path.islink(path) or not os.path.isfile(path):
            return "unknown", "transcript is not a regular file"
        found = dsr.scan_titles(path, deadline, time.monotonic)
        if found is None:
            return "unknown", "transcript not read to the end"
        if found[0] == "protected":
            return "protected", found[1]
        named = named or (found[1] or [""])[0]
    return ("named", named) if named else ("unknown", "no name anywhere")


def remove_subagent_file(root, path, cutoff):
    """Unlink one regular file <root>/<project>/<session id>/subagents/<file> whose mtime, read on the parent's
    descriptor now, is still older than `cutoff`. Raises OSError when it refuses."""
    parts = path[len(root.rstrip("/")) + 1:].split("/")
    if len(parts) != 4 or parts[2] != SUBAGENT_DIR:
        raise OSError("not a subagent transcript path")
    fd, leaf = _open_parent(root, path)
    try:
        st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("is not a regular file")
        if st.st_mtime >= cutoff:
            raise OSError("modified since it was listed")
        os.unlink(leaf, dir_fd=fd)
    finally:
        os.close(fd)


def cmd_subagents(a):
    root = real_root(a.root)
    if root is None:
        print("ERR\tsubagents root %s is missing, a symlink, or not owned by us / writable by others" % a.root)
        return 0
    days = cleanup_period_days(a.settings)
    if days is None:
        print("ERR\tcleanupPeriodDays in %s is absent, unreadable or not a whole number of days, 1 or more; nothing removed" % a.settings)
        return 0
    now = time.time()
    cutoff = now - days * 86400
    deadline = time.monotonic() + a.seconds
    dsr = _sibling("dev-server-reaper.py")
    names = dsr.SessionNames(a.home, write=False)
    for (proj, sid), agents in sorted(subagent_groups(root).items()):
        old = []
        for files in agents.values():
            group = []
            for f in files:
                try:
                    st = os.lstat(f.path)
                except OSError:
                    break
                if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                    break
                group.append((f.path, st.st_blocks * 512))
            else:
                old.append(group)
        if not old:
            continue
        state, why = parent_name(dsr, names, root, sid, deadline)
        if state != "named":
            print("KEEP\t%s\t%s %s" % (sid, state, why))
            continue
        for group in old:
            for path, size in group:
                if time.monotonic() >= deadline:
                    print("ERR\ttime budget spent; the rest waits for the next run")
                    return 0
                if a.mode != "apply":
                    print("WOULD-REMOVE\t%s\t%d" % (path, size))
                    continue
                try:
                    remove_subagent_file(root, path, cutoff)
                except OSError as e:
                    print("ERR\t%s refused: %s" % (path, e))
                    continue
                print("REMOVED\t%s\t%d" % (path, size))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("projects")
    p.add_argument("--root", required=True)
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--match", default="-worktrees-")
    p.set_defaults(fn=cmd_projects)
    r = sub.add_parser("remove")
    r.add_argument("--root", required=True)
    r.add_argument("--list", required=True)
    r.add_argument("--seconds", type=float, default=900)
    r.add_argument("--kind", choices=["d", "f"], default="d", help="d: directory trees, f: regular files")
    r.set_defaults(fn=cmd_remove)
    e = sub.add_parser("evidence")
    e.add_argument("--mode", choices=["shadow", "apply"], default="shadow")
    e.add_argument("--root", action="append", default=[], help="helmway|handoffs|worktrees|archived:<dir>")
    e.add_argument("--days", type=int, default=7)
    e.add_argument("--codex-days", type=int, default=0)
    e.add_argument("--repo", default="theQuert/stima-api")
    e.add_argument("--gh", default="gh")
    e.add_argument("--limit", type=int, default=20000)
    e.add_argument("--hold", required=True, help="the directory entries move to before they are deleted")
    e.add_argument("--hold-days", type=int, default=30)
    e.add_argument("--ref", action="append", default=[], help="a file or directory whose text keeps what it names")
    e.add_argument("--seconds", type=float, default=900)
    e.set_defaults(fn=cmd_evidence)
    t = sub.add_parser("subagents")
    t.add_argument("--mode", choices=["shadow", "apply"], default="shadow")
    t.add_argument("--root", required=True)
    t.add_argument("--settings", default=os.path.expanduser("~/.claude/settings.json"))
    t.add_argument("--home", default=os.path.expanduser("~"))
    t.add_argument("--seconds", type=float, default=900)
    t.set_defaults(fn=cmd_subagents)
    d = sub.add_parser("devprocs")
    d.add_argument("--mode", choices=["shadow", "apply"], default="shadow")
    d.add_argument("--min-age-hours", type=float, default=168)
    d.add_argument("--idle-days", type=float, default=7)
    d.add_argument("--grace", type=float, default=10)
    d.add_argument("--base", default="origin/main")
    d.add_argument("--sessions-dir", default=os.path.expanduser("~/.claude/sessions"))
    d.add_argument("--match", default=r"(?:^|[\s/])(?:next dev|next-server|\S*proxy\.mjs|vite(?: |$)|react-scripts start|webpack serve)")
    d.set_defaults(fn=cmd_devprocs)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
