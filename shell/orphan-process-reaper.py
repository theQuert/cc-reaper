#!/usr/bin/env python3
"""Stop processes no live Claude Code session owns, and a live session's own tool shells that wait forever.

On 2026-11-18 the Mac mini sat at 0% CPU with a 5-minute load of 98 to 127: dev servers, proxies and
`until` shells of dead sessions, and 23 Bash-tool shells of one live session whose wait loops never
ended (two without a `sleep`, 22 hours and 2 days old). No rule reached them: the monitor matches
`claude ... stream-json`, dev-server-reaper.py judges launchers by argv[0] in a worktree,
session-reaper.py closes tmux panes (stima-api#9007).

Two kinds of verdict, both stopped by SIGTERM to the whole tree (children first), a wait, and a
report of the survivors; there is no SIGKILL.

1. A tree reparented to launchd whose owner session is dead. The owner is read, in this order, from
   `CLAUDE_CODE_SESSION_ID` in the environment of the root (one `ps eww` for the host; only that key is
   kept, no environment value is printed or logged; a root with an id is judged by every id in its tree,
   but a root without one never takes its owner from a child), a session scratchpad path
   (`/tmp/claude-<uid>/<project>/<session id>/`) in the root's command line or working directory, the
   `claude-task-worktree` marker of the root's linked worktree (its creator, a weaker owner). Only a root
   shaped like a Claude-started tree (a runtime or shell, the local stack's binary, a scratchpad) is judged,
   never a shared daemon that carries one session's helper. The owner is dead only on positive evidence,
   all of it, and a live claim on the root's linked worktree (`worktree-janitor.sh --claims`) keeps the tree
   whoever the owner is, since a session's id can change while it lives (`/clear`); a claim probe that
   times out (120 s) reads as claimed, and a working directory that cannot be read keeps the tree
   (`KEEP(probe-failed)`):
   - no live pid in `~/.claude/sessions/*.json`, none in the daemon roster `~/.claude/daemon/roster.json`
     (a hosted session is live while its pty host or repl pid is), none in the session state file;
   - the host has a record of it (a transcript under `~/.claude/projects`, or a job directory), so an id
     nothing here knows is unknown, not dead;
   - its transcript was not written in the last hour.
   An owner that cannot be found, an unreadable registry, roster or probe: keep, and say so
   (`KEEP(unknown-owner)`). A tree with several owners goes only when every one is dead.
2. A live session's own Bash-tool shell (`shell-snapshots/snapshot-zsh-` in its command, its parent that
   session's claude process) whose command is a wait loop (`until` or `while` ... `done`) older than
   --loop-hours, or whose loop body does nothing (`do :; done`, no `sleep`, no command) older than
   --spin-minutes. A shell with a descendant older than 10 minutes that is not `sleep` or `tail` is kept,
   spin-shaped or not (the loop ended; the shell runs something). Both kinds keep the lease and serving
   rules of 1.

Age bound (stima-api#12429, `CC_DJ_PROC_AGE_BOUND` off|shadow|apply, default shadow; apply stops with SIGTERM
to the tree like the rest, never SIGKILL): a tree the rules above keep as live is read against its class's
age, after every protection and before the keep. A past-bound tree with nothing to show it is used is
`WOULD-REAP(class age bound signal)` in shadow and stopped in apply; a signal that cannot be read keeps it
as `probe-failed`; a live lease keeps it first, in every class. Classes: workflow-step (a ppid-1 tree with
positive Actions evidence: GITHUB_RUN_ID or GITHUB_ACTIONS in a readable environment, or a cwd under a runner's work
directory; 360 minutes, kept while its run is in progress), dev-server-idle (a tree kept as serving, 72 h; kept by a
connection from outside the tree to a port it listens on, or an owner transcript or worktree touched within 24 h),
owner-live-idle (any other live-owner tree, 72 h; kept by an owner transcript within 24 h, an outside client of a port
it listens on, or 10 s of CPU in 24 h), and unclassified-old (a ppid-1 tree no class covers, 72 h: listed and
counted, never stopped). A tree of a session named AnyFast, anyfast-pricing, infra or relay-sop-N (its Claude Code
name or its tmux session name, from the registry, the job record, the name map this keeps, or the transcript's
title) is only ever listed (stima-api#12289), in every mode; one whose owner no source names is listed as
owner-name-unknown by the age bound, never stopped by it. Any knob value but off or apply is shadow.
Each pass ends with `age-bound: would=N stopped=N unclassified=N kept-past-bound=N oldest=Nh`.

Never touched, owner or no owner: the tmux server, any process `launchctl list` names (whatever the label:
the ci-runner-macos and gce-jit-broker families, Chrome), docker and OrbStack, a claude daemon, a pid the
registry or roster lists as live, any claude or codex process in the tree, a tree holding a live
resource lease (`with_local_resource.py`; while any live lease names no owner pid, such as a
`--detach --ttl` one, every rule-1 tree is kept), a listening tree something is connected to, a never-kill
pid and its descendants, and the reaper's own tree.
"""

import argparse
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


def _sibling(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"),
                                                  Path(__file__).resolve().with_name(name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dsr = _sibling("dev-server-reaper.py")
try:
    session_state = _sibling("session_state.py")
except (OSError, ImportError, SyntaxError):
    session_state = None

processes = dsr.processes   # {pid: (ppid, pgid, rss_kb, lstart, command)}; None when ps fails

UUID = dsr.UUID
ENV_KEY = dsr.ENV_KEY
# A tool shell: `zsh -c source ~/.claude/shell-snapshots/snapshot-zsh-N.sh && ... eval '<the command>'`.
SNAPSHOT = "shell-snapshots/snapshot-zsh-"
# until|while ... do <body> done, the body running to the last `done`. ps shows a newline as \012.
LOOP = re.compile(r"(?<![\w./-])(?:until|while)\s.*?(?<![\w-])do(?![\w-])(.*)(?<![\w-])done(?![\w-])", re.S)
EMPTY_BODY = re.compile(r"(?:[\s;:]|true\b|false\b)*")
PROTECTED_COMMAND = re.compile(
    r"ci-runner-macos|gce-jit-broker|ops/ci-runner/|Runner\.Listener|actions-runner"
    r"|claude\s+(?:daemon|bg-pty-host|bg-spare)\b|/Applications/(?:Docker|OrbStack)")
PROTECTED_TOOL = re.compile(r"(?:tmux|docker|dockerd|containerd|com\.docker\..*|orbstack.*|tailscaled)", re.I)
# What a Claude-spawned detached tree looks like, for the unknown-owner report: a runtime or shell
# root, the local stack's binary, a session scratchpad. Anything else owned by launchd is not reported.
LOOKS = re.compile(r"/\.local-stack/|/claude-\d+/")
OWNER_QUIET_SECONDS = 3600
LONG_CHILD_SECONDS = 600
AGE_MODES = ("off", "shadow", "apply")
BOUND_STEP = 360 * 60
BOUND_IDLE = 72 * 3600
SIGNAL_QUIET = 24 * 3600
CPU_GROWTH_SECONDS = 10
CPU_BASELINE_FROM = 23 * 3600
CPU_BASELINE_UNTIL = 48 * 3600
CPU_STATE = "age-bound-cpu.json"
LIVE_RUN = {"in_progress", "queued", "waiting", "requested", "pending"}
# Whose tree is only ever listed (Leo, stima-api#12289): the session's name, not its id.
PROTECTED_SESSION = dsr.PROTECTED_SESSION
RUN_KEY = re.compile(r"(?:^|\s)GITHUB_RUN_ID=(\d+)(?=\s|$)")
REPO_KEY = re.compile(r"(?:^|\s)GITHUB_REPOSITORY=([\w.-]+/[\w.-]+)(?=\s|$)")
ACTIONS_KEY = re.compile(r"(?:^|\s)GITHUB_ACTIONS=(\S+)(?=\s|$)")
# A runner's work directory: what places a step without its environment (ci-runner-macos/<slot>/_work/...).
RUNNER_WORK = re.compile(r"/ci-runner-macos[^/]*/(?:[^/]+/)*_work/")
SYSTEM_PATH = ("/System/", "/usr/libexec/", "/usr/sbin/", "/usr/bin/", "/sbin/", "/bin/", "/Library/", "/Applications/")
# What a log line must not carry, applied in order: a credential variable, flag or header (the name may
# carry a prefix: OPENAI_API_KEY=, x-api-key:), a Bearer or Basic token, the password of `curl -u`,
# the password of a URL.
MASKS = [
    (re.compile(r"(?i)(--?)?([A-Za-z0-9_-]*?(?:token|key|secret|password|passwd))([ =:]+)\S+"), r"\1\2\3<masked>"),
    (re.compile(r"(?i)\b(Bearer|Basic) \S+"), r"\1 <masked>"),
    (re.compile(r"(?<!\S)(-u \S+?:)\S+"), r"\1<masked>"),
    (re.compile(r"(://[^/@\s]+:)[^/@\s]+@"), r"\1<masked>@"),
]
PYTHON = re.compile(r"(?i)python(?:3(?:\.\d+)?)?")


def mask(text):
    for pattern, replacement in MASKS:
        text = pattern.sub(replacement, text)
    return text


def tool_of(command):
    """The basename of argv[0]; any python (python3.14, a framework `Python`) reads as python3."""
    tool = os.path.basename((command.split() or [""])[0])
    return "python3" if PYTHON.fullmatch(tool) else tool


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run(*argv, timeout=60):
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def env_owners():
    """{pid: session id} from one `ps eww` over the host; None when ps fails. Only the one key is
    kept, the rest of each line is dropped here."""
    out = run("ps", "eww", "-axo", "pid=,command=")
    if out is None:
        return None
    owners = {}
    for line in out.splitlines():
        head = re.match(r"\s*(\d+)\s", line)
        found = ENV_KEY.findall(line) if head else []
        if found:
            owners[int(head.group(1))] = found[-1].lower()   # the environment follows the command
    return owners


def env_scan(rows=None):
    """{"owners", "runs", "repos", "readable"} keyed by pid from one `ps eww` over the host; None when ps
    fails. Only four keys are read, the session id, the run id (digits), the repository and GITHUB_ACTIONS; no environment
    value is printed or logged. readable[pid] says the line carried an environment after the command."""
    out = run("ps", "eww", "-axo", "pid=,command=")
    if out is None:
        return None
    scan = {"owners": {}, "runs": {}, "repos": {}, "actions": {}, "readable": {}}
    for line in out.splitlines():
        head = re.match(r"\s*(\d+)\s(.*)$", line)
        if not head:
            continue
        pid, rest = int(head.group(1)), head.group(2)
        for table, pattern in (("owners", ENV_KEY), ("runs", RUN_KEY), ("repos", REPO_KEY), ("actions", ACTIONS_KEY)):
            found = pattern.findall(rest)
            if found:
                scan[table][pid] = found[-1].lower() if table == "owners" else found[-1]   # the environment follows the command
        if rows is not None and pid in rows:
            command = rows[pid][4]
            scan["readable"][pid] = rest.startswith(command) and bool(rest[len(command):].strip())
    return scan


def env_owners():
    """{pid: session id} from one `ps eww` over the host; None when ps fails."""
    scan = env_scan()
    return None if scan is None else scan["owners"]


def cpu_seconds(text):
    found = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", text)
    if not found:
        return None
    days, hours, minutes, seconds = found.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)


def proc_facts():
    """{pid: (uid, cpu seconds)} of the host; None when ps cannot answer."""
    out = run("ps", "-axo", "pid=,uid=,time=")
    if out is None:
        return None
    facts = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and cpu_seconds(parts[2]) is not None:
            facts[int(parts[0])] = (int(parts[1]), cpu_seconds(parts[2]))
    return facts or None


def read_age_bound(value=None):
    """(mode, note): the mode the argument, else CC_DJ_PROC_AGE_BOUND, else shadow names, compared after strip
    and lower-case; any value other than off or apply is shadow, so a misspelt knob never skips the older
    verdicts. note is the line that names a value that was not written as one of the three, else None."""
    raw = (os.environ.get("CC_DJ_PROC_AGE_BOUND") or "shadow") if value is None else str(value)
    mode = raw.strip().lower()
    if mode not in ("off", "apply"):
        mode = "shadow"
    note = None if raw in AGE_MODES else f"age-bound mode: CC_DJ_PROC_AGE_BOUND={mask(raw)[:40]!r} read as {mode}"
    return mode, note


def age_bound_mode(value=None):
    return read_age_bound(value)[0]


def run_status(run_id, repo):
    """The status `gh run view` reports for a run; None when it cannot be read."""
    binary = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if os.access(p, os.X_OK)), None)
    if binary is None or not repo:
        return None
    out = run(binary, "run", "view", run_id, "--json", "status", "-R", repo)
    try:
        status = json.loads(out)["status"] if out else None
    except (ValueError, KeyError, TypeError):
        return None
    return status if isinstance(status, str) and status else None


def launchd_labels():
    """{pid: label} of running launchd jobs; None when launchctl cannot answer."""
    out = run("launchctl", "list", timeout=30)
    if out is None:
        return None
    labels = {}
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) == 3 and cols[0].isdigit():
            labels[int(cols[0])] = cols[2]
    return labels


def live_sessions(home, alive, now):
    """(session ids, {live pid: session id}) of what is running; None when a registry exists and
    cannot be read, because then nobody knows what is live."""
    ids, pids = set(), {}
    try:
        for record in sorted((home / ".claude" / "sessions").glob("*.json")):
            data = json.loads(record.read_text())
            pid, sid = data.get("pid"), str(data.get("sessionId") or "").lower()
            if isinstance(pid, int) and sid and alive(pid):
                ids.add(sid)
                pids[pid] = sid
        roster = home / ".claude" / "daemon" / "roster.json"
        if roster.exists():
            data = json.loads(roster.read_text())
            for worker in (data.get("workers") or {}).values():
                sid = str(worker.get("sessionId") or "").lower()
                held = [p for p in (worker.get("pid"), worker.get("replPid")) if isinstance(p, int) and alive(p)]
                if held:
                    ids.add(sid)
                    pids.update({p: sid for p in held})
            daemon = data.get("supervisorPid")
            if isinstance(daemon, int) and alive(daemon):
                pids[daemon] = ""
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    if session_state is not None:
        doc = session_state.read(home / ".cc-reaper" / "state" / "sessions.json", now=now)
        ids |= {sid.lower() for sid in session_state.by_sid(doc)}
    return ids, pids


def transcript_age(sid, home, now):
    """Seconds since the session's transcript (or job record) was written; None when the host has none."""
    found = list((home / ".claude" / "projects").glob(f"*/{sid}.jsonl"))
    found += list((home / ".claude" / "jobs").glob(f"{sid[:8]}/state.json"))
    times = []
    for path in found:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(0.0, now - max(times)) if times else None


def marker_owner(where):
    """(creator session id, worktree) from the claude-task-worktree marker of the linked worktree
    holding `where`; (None, None) when there is none."""
    worktree = dsr.linked_worktree(where) if where else None
    gitdir = run("git", "-C", str(worktree), "rev-parse", "--absolute-git-dir", timeout=30) if worktree else None
    if not gitdir:
        return None, None
    try:
        first = (Path(gitdir.strip()) / "claude-task-worktree").read_text().split()[:1]
    except OSError:
        return None, None
    return (first[0].lower(), worktree) if first and re.fullmatch(UUID, first[0]) else (None, None)


def lease_owners(home, alive, now):
    """(owner pids, unowned) of the resource leases (`with_local_resource.py`) still live. A lease is
    live while its ttl has not run out and, when it names an owner pid, that pid is alive. `unowned`
    is true while any live lease names no owner pid: a `--detach --ttl` lease deliberately has none,
    and the resource it covers lives in some other tree, so nothing can say whose it is and every
    tree is kept (conservative on purpose)."""
    root = os.environ.get("STIMA_LOCAL_RESOURCE_LOCK_DIR")
    base = Path(root).expanduser() if root else home / ".cache" / "stima-api" / "resource-locks"
    owners, unowned = set(), False
    for path in (base / "leases").glob("*.lease"):
        try:
            record = json.loads(path.read_text())
            owner, ttl = int(record.get("owner_pid") or 0), record.get("ttl")
            expired = bool(ttl) and now > float(record.get("started") or 0) + float(ttl)
        except (OSError, ValueError, TypeError):
            continue
        if expired:
            continue
        if owner and alive(owner):
            owners.add(owner)
        elif not owner and ttl:
            unowned = True
    return owners, unowned


def wait_loop(command):
    """(True, spin) when the command is a wait loop; spin when its body runs nothing."""
    match = LOOP.search(command.replace("\\012", "\n"))
    if not match:
        return False, False
    return True, EMPTY_BODY.fullmatch(match.group(1)) is not None


def long_lived_child(rows, members, root, now):
    """Whether a descendant of the shell, other than sleep or tail, is older than LONG_CHILD_SECONDS.
    A shell stuck in its loop has only seconds-old condition commands under it; a long-lived child
    means the loop ended and the shell is running something. A start time that cannot be read counts."""
    for pid in members:
        tool = os.path.basename((rows[pid][4].split() or [""])[0])
        if pid == root or tool in ("sleep", "tail"):
            continue
        begun = dsr.started(rows[pid][3])
        if begun is None or now - begun > LONG_CHILD_SECONDS:
            return True
    return False


def describe(command):
    """What a log line says of a process: the basename of argv[0]; for a tool shell also the start of
    the command it evals (credentials masked first, then cut)."""
    text = tool_of(command) or "?"
    if SNAPSHOT in command and "eval '" in command:
        text += " eval '" + mask(command.split("eval '", 1)[1].replace("\\012", " "))[:80]
    return text


def label(pid, row, owner=None):
    return f"pid={pid} owner={(owner or '-')[:8]} cmd={describe(row[4])!r}"


def ancestors(rows, pid):
    found = set()
    while pid in rows and pid not in found and pid > 1:
        found.add(pid)
        pid = rows[pid][0]
    return found


def why_protected(rows, members, own, live_pids, labels, keep):
    parents = {p: r[0] for p, r in rows.items()}
    for pid in members:
        command = rows[pid][4]
        tool = tool_of(command).rstrip(":")
        if pid in own:
            return "the reaper's own tree"
        if pid in live_pids:
            return f"live session process {pid}"
        if pid in labels:
            return f"launchd job {labels[pid]}"
        if PROTECTED_COMMAND.search(command) or PROTECTED_TOOL.fullmatch(tool):
            return f"protected family at pid {pid}"
        if dsr.AGENT.search(command):
            return f"an agent process, pid {pid}, in the tree"
        if dsr.never_kill(pid, parents, keep):
            return f"never-kill pid at {pid}"
    return None


def hours(seconds):
    return int(seconds // 3600)


def load_cpu(path, now):
    """{tree key: [(time, cpu seconds)]}; a sample that is not two finite numbers, or is dated after now, is
    no sample, and a file that cannot be read is no samples."""
    try:
        data = json.loads(path.read_text())["samples"]
        items = data.items()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    samples = {}
    for key, values in items:
        kept = []
        for value in values if isinstance(values, list) else []:
            try:
                then, cpu = float(value[0]), float(value[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if math.isfinite(then) and math.isfinite(cpu) and then <= now:
                kept.append((then, cpu))
        if kept:
            samples[str(key)] = kept
    return samples


def save_cpu(path, samples):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"samples": samples}))
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def reap(apply=False, loop_hours=24, spin_minutes=10, grace=10, claim_timeout=120, now=None, home=None, send=os.kill,
         sleep=time.sleep, alive=pid_alive, janitor=None, self_pid=None, keep_pids=None, age_bound=None, state_dir=None):
    """Print one line per decision and a summary; return (stopped, candidates)."""
    now = time.time() if now is None else now
    home = Path.home() if home is None else Path(home)
    mode, mode_note = read_age_bound(age_bound)
    if mode_note:
        print(mode_note)
    state_dir = Path(state_dir or os.environ.get("CC_DJ_PROC_AGE_BOUND_STATE_DIR") or home / ".cc-reaper" / "state")
    janitor = janitor or home / ".cc-reaper" / "worktree-janitor.sh"
    keep = dsr.never_kill_pids() if keep_pids is None else set(keep_pids)
    rows = processes()
    scan = env_scan(rows)
    owners = None if scan is None else scan["owners"]
    labels = launchd_labels()
    live = live_sessions(home, alive, now)
    if rows is None or owners is None or labels is None or live is None:
        raise RuntimeError("ps, launchctl or the session registry could not answer; kept everything")
    live_ids, live_pids = live
    own = ancestors(rows, os.getpid() if self_pid is None else self_pid)
    leases, unowned_lease = lease_owners(home, alive, now)
    # Every pass, in every mode: the name map keeps a session's names after it leaves the registry.
    names = dsr.SessionNames(home, state_dir, now, write=True)
    facts = proc_facts() if mode != "off" else None
    cpu_path = state_dir / CPU_STATE
    samples = load_cpu(cpu_path, now) if mode != "off" else {}
    cache = {}
    verdicts = []   # (root, label text, reason)
    bounded = {}    # root -> recheck of an age-bound verdict: None while it stands, else why it no longer does
    bound = {"would": 0, "stopped": 0, "unclassified": 0, "kept": 0, "oldest": 0.0}
    kept = 0

    def keep_line(why, pid, owner=None, note=""):
        nonlocal kept
        kept += 1
        print(f"KEEP({why}) {label(pid, rows[pid], owner)}{note}")

    def protected_owner(sids):
        return names.protected(sids)

    def list_protected(pid, name, owner=None):
        nonlocal kept
        kept += 1
        begun = dsr.started(rows[pid][3])
        age = hours(now - begun) if begun is not None else 0
        print(f"LIST(protected: #12289 session={name} age={age}h) {label(pid, rows[pid], owner)}")

    def serving(members, fresh=False):
        if "ports" not in cache or fresh:
            cache["ports"], cache["connected"] = dsr.listening(), None
        ports = cache["ports"]
        if ports is None:
            return "probe-failed"
        listens = {p for pid in members for p in ports.get(pid, ())}
        if not listens:
            return None
        if cache["connected"] is None:
            cache["connected"] = dsr.connected()
        if cache["connected"] is None:
            return "probe-failed"
        return "serving" if listens & cache["connected"] else None

    def ports_now(fresh):
        """{pid: {port}} of the listeners; None when lsof cannot answer."""
        if fresh:
            return dsr.listening()
        if "ports" not in cache:
            cache["ports"], cache["connected"] = dsr.listening(), None
        return cache["ports"]

    def conns_now(fresh):
        if fresh or "connections" not in cache:
            cache["connections"] = dsr.connections()
        return cache["connections"]

    def leased(members, fresh):
        """The lease that keeps the tree (with_local_resource.py), read again at the recheck; None when none does."""
        held, unowned = lease_owners(home, alive, now) if fresh else (leases, unowned_lease)
        if held & set(members):
            return "lease"
        return "unowned-lease" if unowned else None

    def run_state(run_id, repo, fresh):
        if fresh or ("run", run_id) not in cache:
            cache[("run", run_id)] = run_status(run_id, repo)
        return cache[("run", run_id)]

    def step_marker(root, members):
        """(run id, repository) when the tree is a workflow step; None when nothing marks it. Only positive
        Actions evidence marks one: GITHUB_RUN_ID or GITHUB_ACTIONS in a readable environment of the root or a
        member, or a working directory under a runner's work directory. Script text alone marks nothing."""
        pids = [root] + list(members)
        run_id = next((scan["runs"][p] for p in pids if p in scan["runs"]), None)
        repo = next((scan["repos"][p] for p in pids if p in scan["repos"]), None)
        if run_id or any(p in scan["actions"] for p in pids):
            return run_id, repo
        where = dsr.cwd(root)
        return (None, None) if where is not None and RUNNER_WORK.search(f"{where}/") else None

    def tree_cpu(members, root):
        """The CPU seconds of the members present in both listings; None when the root is not in them."""
        if facts is None or root not in facts:
            return None
        return sum(facts[p][1] for p in members if p in facts)

    def judge_bound(kind, root, members, sids, table, fresh=False):
        """None while the tree is inside its class's bound, else (state, class, age, bound, signal, extra) with
        state `keep` (a live signal, or one that could not be read) or `would` (nothing shows it is used)."""
        begun = dsr.started(table[root][3])
        if begun is None:
            return None
        age = now - begun
        if kind == "owner-live":
            if age < BOUND_STEP:
                return None
            marker = step_marker(root, members)
            if marker:
                run_id, repo = marker
                lease = leased(members, fresh)
                if lease:
                    return "keep", "workflow-step", age, BOUND_STEP, lease, ""
                if run_id is None:
                    if not scan["readable"].get(root):
                        return "keep", "workflow-step", age, BOUND_STEP, "probe-failed:environment", ""
                    return "would", "workflow-step", age, BOUND_STEP, "none", " run=none"
                status = run_state(run_id, repo, fresh)
                if status is None:
                    return "keep", "workflow-step", age, BOUND_STEP, "probe-failed:gh-run-view", f" run={run_id}"
                if status in LIVE_RUN:
                    return "keep", "workflow-step", age, BOUND_STEP, f"run-{status}", f" run={run_id} status={status}"
                if status == "completed":
                    return "would", "workflow-step", age, BOUND_STEP, "none", f" run={run_id} status={status}"
                return "keep", "workflow-step", age, BOUND_STEP, "probe-failed:gh-run-status", f" run={run_id} status={status}"
            key = f"{root}-{int(begun)}"
            current = tree_cpu(members, root)
            history = samples.get(key, [])
            if current is not None and age >= BOUND_IDLE - SIGNAL_QUIET and not fresh:
                samples[key] = [(t, c) for t, c in history if now - t <= CPU_BASELINE_UNTIL + 3600][-120:] + [(now, current)]
            if age < BOUND_IDLE:
                return None
            lease = leased(members, fresh)
            if lease:
                return "keep", "owner-live-idle", age, BOUND_IDLE, lease, ""
            ages = [transcript_age(i, home, now) for i in sids]
            if any(a is None for a in ages):
                return "keep", "owner-live-idle", age, BOUND_IDLE, "probe-failed:transcript", ""
            if min(ages) < SIGNAL_QUIET:
                return "keep", "owner-live-idle", age, BOUND_IDLE, f"owner-transcript-{hours(min(ages))}h", ""
            # A live owner's tree that listens is used while a client outside it is connected.
            ports = ports_now(fresh)
            if ports is None:
                return "keep", "owner-live-idle", age, BOUND_IDLE, "probe-failed:listening", ""
            listens = {p for pid in members for p in ports.get(pid, ())}
            if listens:
                conns = conns_now(fresh)
                if conns is None:
                    return "keep", "owner-live-idle", age, BOUND_IDLE, "probe-failed:connections", ""
                if dsr.outside_client(conns, members, listens):
                    return "keep", "owner-live-idle", age, BOUND_IDLE, "outside-connection", ""
            if current is None:
                return "keep", "owner-live-idle", age, BOUND_IDLE, "probe-failed:cpu", ""
            base = [(t, c) for t, c in history if CPU_BASELINE_FROM <= now - t <= CPU_BASELINE_UNTIL]
            if not base:
                return "keep", "owner-live-idle", age, BOUND_IDLE, "cpu-baseline-pending", ""
            then, before = max(base)
            grown = max(0, current - before)
            if grown >= CPU_GROWTH_SECONDS:
                return "keep", "owner-live-idle", age, BOUND_IDLE, f"cpu+{int(grown)}s", f" cpu-window={(now - then) / 3600:.1f}h"
            return "would", "owner-live-idle", age, BOUND_IDLE, "none", f" transcript={hours(min(ages))}h cpu=+{int(grown)}s/{(now - then) / 3600:.1f}h"
        if age < BOUND_IDLE:
            return None
        lease = leased(members, fresh)
        if lease:
            return "keep", "dev-server-idle", age, BOUND_IDLE, lease, ""
        ports = ports_now(fresh)
        if ports is None:
            return "keep", "dev-server-idle", age, BOUND_IDLE, "probe-failed:listening", ""
        listens = {p for pid in members for p in ports.get(pid, ())}
        conns = conns_now(fresh)
        if conns is None:
            return "keep", "dev-server-idle", age, BOUND_IDLE, "probe-failed:connections", ""
        if dsr.outside_client(conns, members, listens):
            return "keep", "dev-server-idle", age, BOUND_IDLE, "outside-connection", ""
        ages = [transcript_age(i, home, now) for i in sids]
        if any(a is None for a in ages):
            return "keep", "dev-server-idle", age, BOUND_IDLE, "probe-failed:transcript", ""
        if min(ages) < SIGNAL_QUIET:
            return "keep", "dev-server-idle", age, BOUND_IDLE, f"owner-transcript-{hours(min(ages))}h", ""
        where = dsr.cwd(root)
        if where is None:
            return "keep", "dev-server-idle", age, BOUND_IDLE, "probe-failed:cwd", ""
        worktree = dsr.linked_worktree(where)
        if worktree is not None:
            idle = dsr.worktree_idle(worktree, now)
            if idle is None:
                return "keep", "dev-server-idle", age, BOUND_IDLE, "probe-failed:worktree", ""
            if idle < SIGNAL_QUIET:
                return "keep", "dev-server-idle", age, BOUND_IDLE, f"worktree-modified-{hours(idle)}h", ""
        return "would", "dev-server-idle", age, BOUND_IDLE, "none", ""

    def recheck(result):
        """None while a verdict still stands at the recheck, else why it no longer does; a probe that fails
        there keeps the tree as it would at the scan."""
        if result is None:
            return "inside its bound"
        if result[0] == "would":
            return None
        return result[4] if result[4].startswith("probe-failed") else f"a signal appeared: {result[4]}"

    def age_bound_line(kind, root, members, sids, why, owner, owner_ids):
        """Judge a tree the rules above keep as live; True when the age bound has said what to print. The
        tree is kept in every case but a `would` in apply, which becomes a verdict to stop. owner_ids are every
        session id the tree was judged by: one that no source can name keeps the tree (a protected session
        cannot be ruled out), listed as owner-name-unknown."""
        nonlocal kept
        if mode == "off":
            return False
        result = judge_bound(kind, root, members, sids, rows)
        if result is None:
            return False
        state, cls, age, limit, signal_text, extra = result
        bound["oldest"] = max(bound["oldest"], age)
        detail = f"age={hours(age)}h bound={hours(limit)}h signal={signal_text}{extra}"
        if state == "keep":
            if not signal_text.startswith("probe-failed") and signal_text != "cpu-baseline-pending":
                bound["kept"] += 1
            keep_line(why, root, owner, f" age-bound: class={cls} {detail}")
            return True
        unnamed = names.unnamed(owner_ids)
        if unnamed:
            kept += 1
            print(f"LIST(owner-name-unknown: class={cls} {detail} sessions={','.join(i[:8] for i in unnamed)}) "
                  f"{label(root, rows[root], owner)}")
            return True
        bound["would"] += 1
        if apply and mode == "apply":
            sids_now = list(sids)
            bounded[root] = lambda fresh, members_now: recheck(
                judge_bound(kind, root, members_now, sids_now, fresh, fresh=True))
            verdicts.append((root, owner, f"age-bound {cls} {detail}; {len(members)} processes"))
            return True
        kept += 1
        print(f"WOULD-REAP({cls} {detail}) {label(root, rows[root], owner)}")
        return True

    # 1. Trees reparented to launchd whose owner is gone.
    shaped = set()
    for root in sorted(rows):
        ppid, _, _, lstart, command = rows[root]
        if ppid != 1:
            continue
        members = dsr.tree(rows, root)
        if not (tool_of(command) in dsr.SERVER_ROOTS or LOOKS.search(command)):
            continue   # a shared daemon carrying one session's helper is not that session's tree
        shaped.add(root)
        # A root with an id of its own is judged by every id in its tree; one without takes its owner
        # from its own scratchpad path, working directory or marker, never from a child.
        tree_ids = sorted({owners[p] for p in members if p in owners})
        ids = tree_ids if root in owners else []
        sid = ids[0] if ids else None
        protected = why_protected(rows, members, own, live_pids, labels, keep)
        if protected:
            keep_line(f"protected: {protected}", root, sid)
            continue
        named = protected_owner(tree_ids)
        if named:
            list_protected(root, named, sid)
            continue
        # A child's id never proves the owner dead, but a live one anywhere in the tree is evidence against it.
        live_member = next((i for i in tree_ids if i in live_ids), None)
        if live_member:
            if not age_bound_line("owner-live", root, members, [live_member], "owner-live", live_member, tree_ids):
                keep_line("owner-live", root, live_member)
            continue
        where = None
        if not ids:
            ids = sorted(set(dsr.scratch_sessions(None, [command])))
            if not ids:
                where = dsr.cwd(root)
                ids = sorted(dsr.scratch_sessions(where, []))
            if not ids:
                ids = [i for i in [marker_owner(where)[0]] if i]
        if not ids:
            keep_line("unknown-owner", root)
            continue
        sid = ids[0]
        named = protected_owner(ids)
        if named:
            list_protected(root, named, sid)
            continue
        if any(i in live_ids for i in ids):
            if not age_bound_line("owner-live", root, members, [i for i in ids if i in live_ids], "owner-live", sid, ids):
                keep_line("owner-live", root, sid)
            continue
        ages = [transcript_age(i, home, now) for i in ids]
        if any(a is None for a in ages):
            keep_line("unknown-owner", root, sid)
            continue
        if any(a < OWNER_QUIET_SECONDS for a in ages):
            keep_line("owner-recent", root, sid)
            continue
        # A session's id can change while it lives (/clear), so a dead id proves nothing about a
        # worktree a live session still claims, whoever the owner was found to be.
        where = where or dsr.cwd(root)
        if where is None:
            keep_line("probe-failed", root, sid)
            continue
        worktree = dsr.linked_worktree(where)
        # A claim probe that times out reads as claimed (dsr.claim_level answers 2): the tree is kept.
        if worktree is not None and cache.setdefault(
                ("claim", worktree), dsr.claim_level(worktree, janitor, claim_timeout)) != 0:
            keep_line("owner-claimed", root, sid)
            continue
        if unowned_lease or leases & set(members):
            keep_line("lease", root, sid)
            continue
        busy = serving(members)
        if busy:
            if busy != "serving" or not age_bound_line("serving", root, members, ids, busy, sid, ids):
                keep_line(busy, root, sid)
            continue
        verdicts.append((root, sid, f"its session ended; {len(members)} processes"))

    # 2. A live session's own tool shells that wait.
    for pid, (ppid, _, _, lstart, command) in sorted(rows.items()):
        if SNAPSHOT not in command or ppid not in live_pids or not live_pids[ppid]:
            continue
        is_loop, spin = wait_loop(command)
        begun = dsr.started(lstart)
        if not is_loop or begun is None:
            continue
        age = now - begun
        if age < (spin_minutes * 60 if spin else loop_hours * 3600):
            continue
        if owners.get(pid, live_pids[ppid]) != live_pids[ppid]:
            keep_line("owner-differs", pid, owners.get(pid))
            continue
        members = dsr.tree(rows, pid)
        protected = why_protected(rows, members, own, live_pids, labels, keep)
        if protected:
            keep_line(f"protected: {protected}", pid, live_pids[ppid])
            continue
        named = protected_owner([live_pids[ppid]])
        if named:
            list_protected(pid, named, live_pids[ppid])
            continue
        if long_lived_child(rows, members, pid, now):
            keep_line("long-child", pid, live_pids[ppid])
            continue
        if leases & set(members):
            keep_line("lease", pid, live_pids[ppid])
            continue
        busy = serving(members)
        if busy:
            keep_line(busy, pid, live_pids[ppid])
            continue
        shape = "a loop that runs nothing" if spin else "a wait loop"
        verdicts.append((pid, live_pids[ppid], f"{shape} of a live session for {age / 3600:.1f}h; {len(members)} processes"))

    # 3. A ppid-1 tree of this user that no class above covers, past the bound: listed and counted, never stopped.
    if mode != "off":
        if facts is None:
            print("LIST(age-bound: probe-failed: the process listing of uid and CPU time could not be read; unclassified trees not listed)")
        for root in sorted(rows):
            ppid, _, _, lstart, command = rows[root]
            begun = dsr.started(lstart)
            if (ppid != 1 or root in shaped or facts is None or root not in facts or facts[root][0] != os.getuid()
                    or begun is None or now - begun < BOUND_IDLE or command.startswith(SYSTEM_PATH)):
                continue
            members = dsr.tree(rows, root)
            if why_protected(rows, members, own, live_pids, labels, keep):
                continue
            bound["unclassified"] += 1
            bound["oldest"] = max(bound["oldest"], now - begun)
            print(f"LIST(unclassified-old age={hours(now - begun)}h cmd={describe(command)!r}) pid={root}")

    stopped = 0
    chosen = {}
    if verdicts and apply:
        # Processes again, right before signalling: the scan and the probes can be minutes old.
        fresh = processes()
        for root, sid, why in verdicts:
            text = label(root, rows[root], sid)
            if fresh is None or root not in fresh or fresh[root][3] != rows[root][3]:
                print(f"KEEP(changed) {text}")
                continue
            members = dsr.tree(fresh, root)
            protected = why_protected(fresh, members, own, live_pids, labels, keep)
            if protected:
                print(f"KEEP(protected: {protected} at the recheck) {text}")
                continue
            again = bounded[root](fresh, members) if root in bounded else None
            if again:
                print(f"KEEP(age-bound: {again} at the recheck) {text}")
                continue
            chosen[root] = (text, why, members, {p: fresh[p][3] for p in members})
    else:
        for root, sid, why in verdicts:
            print(f"CANDIDATE {label(root, rows[root], sid)} ({why})")
    if chosen:
        order = [p for root in chosen for p in reversed(chosen[root][2])]   # a tree's children first
        snapshot = {p: s for root in chosen for p, s in chosen[root][3].items()}
        now_rows = processes() or {}
        sent = []
        for pid in order:
            if pid in now_rows and now_rows[pid][3] == snapshot[pid]:
                try:
                    send(pid, signal.SIGTERM)
                    sent.append(pid)
                except (ProcessLookupError, PermissionError):
                    pass
        sleep(grace)
        after = processes() or {}
        left = [p for p in sent if p in after and after[p][3] == snapshot[p]]
        for root, (text, why, members, _) in chosen.items():
            if any(p in sent for p in members):
                stopped += 1
                bound["stopped"] += root in bounded
                print(f"STOPPED {text} ({why})")
            else:
                print(f"KEEP(changed) {text}")
        for pid in left:
            print(f"SURVIVOR pid={pid} cmd={describe(after[pid][4])!r} (still running {grace}s after SIGTERM; not killed)")
    print(f"orphan processes: stopped={stopped}/{len(verdicts)} kept={kept}" + ("" if apply else " (report only)"))
    if mode != "off":
        live_keys = {f"{pid}-{int(dsr.started(row[3]) or 0)}" for pid, row in rows.items()}
        save_cpu(cpu_path, {k: v for k, v in samples.items() if k in live_keys})
        print(f"age-bound: would={bound['would']} stopped={bound['stopped']} unclassified={bound['unclassified']} "
              f"kept-past-bound={bound['kept']} oldest={hours(bound['oldest'])}h")
    return stopped, len(verdicts)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("report", "apply"))
    parser.add_argument("--loop-hours", type=float, default=24)
    parser.add_argument("--spin-minutes", type=float, default=10)
    parser.add_argument("--grace-seconds", type=int, default=10)
    parser.add_argument("--age-bound", default=None,
                        help="off, shadow or apply; any other value is shadow (default: CC_DJ_PROC_AGE_BOUND, else shadow)")
    args = parser.parse_args()
    if args.loop_hours <= 0 or args.spin_minutes <= 0:
        raise ValueError("the age bounds must be positive")
    reap(apply=args.mode == "apply", loop_hours=args.loop_hours, spin_minutes=args.spin_minutes,
         grace=args.grace_seconds, age_bound=args.age_bound)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        print(f"orphan processes: SKIP {error}", file=sys.stderr)
        sys.exit(1)
