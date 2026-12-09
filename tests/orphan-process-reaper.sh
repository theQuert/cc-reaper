#!/usr/bin/env bash
# shell/orphan-process-reaper.py stops a process only on positive evidence its owning Claude Code
# session is dead (or, for a live session's own Bash-tool shell, that it waited past a bound).
#
# Nothing here can signal a real process: `ps`, `lsof` and `launchctl` are fixture scripts on PATH,
# `kill` is a recording function handed to the reaper, and fixture pids (7000000+) are above any
# reachable pid_max. HOME is a sandbox, so the session registry, the roster, the transcripts and
# the leases are fixtures too. Every case asserts on what WOULD have been signalled.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export OPR_SOURCE="${OPR_SOURCE:-$ROOT_DIR/shell/orphan-process-reaper.py}"
SANDBOX="$(mktemp -d "${TMPDIR:-/tmp}/cc-opr.XXXXXX")"
trap 'rm -rf "$SANDBOX"' EXIT
export OPR_SANDBOX="$SANDBOX"
mkdir -p "$SANDBOX/bin" "$SANDBOX/fake" "$SANDBOX/home"

# The fixture commands read what the case wrote under $OPR_SANDBOX/fake.
cat > "$SANDBOX/bin/ps" <<'FAKE'
#!/usr/bin/env bash
F="$OPR_SANDBOX/fake"
case " $* " in
  *" eww "*) cat "$F/ps.env" ;;
  *"pid=,uid=,time="*) [ -f "$F/ps.facts" ] && cat "$F/ps.facts" || exit 1 ;;
  *) cat "$F/ps.table" ;;
esac
FAKE
cat > "$SANDBOX/bin/lsof" <<'FAKE'
#!/usr/bin/env bash
F="$OPR_SANDBOX/fake"
case " $* " in
  *" -sTCP:LISTEN "*) cat "$F/lsof.listen" ;;
  *" -sTCP:ESTABLISHED "*)
    # -Fpn is the per-process listing of the age-bound check; no lsof.conns file is a probe that fails.
    if [[ " $* " == *" -Fpn "* ]]; then [ -f "$F/lsof.conns" ] && cat "$F/lsof.conns" || exit 1
    else cat "$F/lsof.established"; fi ;;
  *" -d cwd "*)
    pid=""; prev=""
    for a in "$@"; do [ "$prev" = "-p" ] && pid="$a"; prev="$a"; done
    # A process with no fixture runs in /, not a repository; cwd.<pid>.fail is a probe that fails.
    if [ -f "$F/cwd.$pid.fail" ]; then exit 1
    elif [ -f "$F/cwd.$pid" ]; then printf 'p%s\nn%s\n' "$pid" "$(cat "$F/cwd.$pid")"
    else printf 'p%s\nn/\n' "$pid"; fi ;;
  *) exit 1 ;;
esac
FAKE
cat > "$SANDBOX/bin/gh" <<'FAKE'
#!/usr/bin/env bash
# `gh run view <id> --json status [-R repo]`: the status the case wrote to fake/gh.<id>; none is a failing call.
F="$OPR_SANDBOX/fake"
echo "$*" >> "$F/gh.calls"
[ -f "$F/gh.$3" ] || exit 1
printf '{"status":"%s"}\n' "$(cat "$F/gh.$3")"
FAKE
cat > "$SANDBOX/bin/launchctl" <<'FAKE'
#!/usr/bin/env bash
cat "$OPR_SANDBOX/fake/launchctl.out"
FAKE
chmod +x "$SANDBOX/bin/ps" "$SANDBOX/bin/lsof" "$SANDBOX/bin/launchctl" "$SANDBOX/bin/gh"
export PATH="$SANDBOX/bin:$PATH"
export HOME="$SANDBOX/home"
export CC_NEVER_KILL_PIDS=""
# The cases of 1 to 10 are about the verdicts that existed before the age bound; section 11 sets the mode itself.
export CC_DJ_PROC_AGE_BOUND=off

python3 -I - <<'PY'
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

SOURCE = os.environ["OPR_SOURCE"]
SANDBOX = Path(os.environ["OPR_SANDBOX"])
FAKE = SANDBOX / "fake"
HOME = Path(os.environ["HOME"])
LIVE = "11111111-1111-4111-8111-111111111111"      # a session in ~/.claude/sessions with a live pid
DAEMON = "22222222-2222-4222-8222-222222222222"    # a session only the daemon roster lists
DEAD = "33333333-3333-4333-8333-333333333333"      # a session that ended: transcript, no registry
DEAD2 = "44444444-4444-4444-8444-444444444444"
FRESH = "55555555-5555-4555-8555-555555555555"     # not live, but its transcript was written minutes ago
NOREC = "66666666-6666-4666-8666-666666666666"     # an id nothing on this host has a record of


def v(*parts):
    """A fixture value, joined at run time: a secret scanner reading this file must not see a credential shape."""
    return "".join(parts)


SECRET = v("hunter2", "-do-not-log")
HOUR, MIN = 3600, 60
failures = 0


def ok(msg):
    print(f"ok - {msg}")


def bad(msg):
    global failures
    failures += 1
    print(f"not ok - {msg}")


def check(cond, msg):
    ok(msg) if cond else bad(msg)


if not Path(SOURCE).exists():
    bad(f"{SOURCE} does not exist")
    sys.exit(1)
spec = importlib.util.spec_from_file_location("orphan_process_reaper", SOURCE)
opr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(opr)

NOW = time.time()


def lstart(age):
    return time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(NOW - age))


class World:
    """One fixture host: processes, their environment's session id, the registry, the roster."""

    def __init__(self):
        self.rows = {}
        self.env = {}
        self.sent = []
        for p in FAKE.iterdir():
            p.unlink()
        for d in ("sessions", "daemon", "projects", "jobs"):
            subprocess.run(["rm", "-rf", str(HOME / ".claude" / d)], check=True)
            (HOME / ".claude" / d).mkdir(parents=True)
        subprocess.run(["rm", "-rf", str(HOME / ".cache"), str(HOME / ".cc-reaper")], check=True)
        self.cpu = {}
        self.uid = {}
        self.no_facts = set()   # pids the uid/CPU listing leaves out (a child that exited between the two listings)
        (HOME / ".cache/stima-api/resource-locks/leases").mkdir(parents=True)
        (FAKE / "launchctl.out").write_text("PID\tStatus\tLabel\n")
        (FAKE / "lsof.listen").write_text("p7999000\nn*:22\n")                 # a host always has listeners
        (FAKE / "lsof.established").write_text("n127.0.0.1:443->127.0.0.1:55555\n")  # and connections
        self.alive = set()
        self.roster = {}

    def proc(self, pid, ppid, age, command, sid=None, extra_env=""):
        self.rows[pid] = (ppid, age, command)
        env = f"HOME=/x PATH=/usr/bin {extra_env}"
        if sid:
            env += f" CLAUDE_CODE_SESSION_ID={sid}"
        self.env[pid] = env
        self.alive.add(pid)

    def session(self, pid, sid, kind="interactive", name=None, tmux=None):
        """A live claude process registered the way Claude Code registers it (tmux: `<session>:@N.%N`)."""
        self.proc(pid, 1, 3 * 86400, "/Users/x/.local/share/claude/versions/2.1.323 --resume", sid)
        record = {"pid": pid, "sessionId": sid, "kind": kind}
        if name:
            record["name"] = name
        if tmux:
            record["tmux"] = tmux
        (HOME / ".claude/sessions" / f"{pid}.json").write_text(json.dumps(record))

    def job(self, sid, name):
        """The record a background or ended session leaves: ~/.claude/jobs/<first 8>/state.json."""
        path = HOME / ".claude/jobs" / sid[:8] / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": sid, "name": name, "state": "done"}))
        os.utime(path, (NOW - 5 * 86400, NOW - 5 * 86400))

    def established(self, *conns):
        """ESTABLISHED TCP connections as (pid, local endpoint, remote endpoint): the two listings lsof answers."""
        (FAKE / "lsof.established").write_text("".join(f"n{local}->{remote}\n" for _, local, remote in conns))
        lines = []
        for pid in sorted({c[0] for c in conns}):
            lines.append(f"p{pid}")
            lines += [f"n{local}->{remote}" for p, local, remote in conns if p == pid]
        (FAKE / "lsof.conns").write_text("\n".join(lines) + "\n")

    def transcript(self, sid, age, title=None):
        """A transcript; title adds the custom-title record /rename writes, with other records after it."""
        path = HOME / ".claude/projects/-x" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "{}\n"
        if title:
            text += json.dumps({"type": "custom-title", "customTitle": "older-name", "sessionId": sid}) + "\n"
            text += json.dumps({"type": "custom-title", "customTitle": title, "sessionId": sid}) + "\n"
            text += json.dumps({"type": "last-prompt", "sessionId": sid}) + "\n"
        path.write_text(text)
        os.utime(path, (NOW - age, NOW - age))

    def write(self):
        lines = []
        for pid, (ppid, age, command) in sorted(self.rows.items()):
            lines.append(f"{pid} {ppid} {pid} 1024 {lstart(age)} {command}")
        (FAKE / "ps.table").write_text("\n".join(lines) + "\n")
        (FAKE / "ps.env").write_text("\n".join(f"{pid} {self.rows[pid][2]} {env}" for pid, env in sorted(self.env.items())) + "\n")
        (FAKE / "ps.facts").write_text("".join(f"{pid} {self.uid.get(pid, os.getuid())} {self.cpu.get(pid, '0:00.00')}\n"
                                               for pid in sorted(self.rows) if pid not in self.no_facts))
        if self.roster:
            (HOME / ".claude/daemon/roster.json").write_text(json.dumps({"supervisorPid": 7000900, "workers": self.roster}))

    def run(self, apply=True, **kw):
        self.write()
        self.sent = []
        at = kw.pop("now", NOW)

        def send(pid, sig):
            self.sent.append((pid, sig))

        buf = io.StringIO()
        kw.setdefault("self_pid", 7999999)
        kw.setdefault("janitor", str(SANDBOX / "janitor-free.sh"))
        with contextlib.redirect_stdout(buf):
            result = opr.reap(apply=apply, now=at, send=send, sleep=lambda s: None, home=HOME,
                              alive=lambda pid: pid in self.alive, **kw)
        self.out = buf.getvalue()
        return result

    def stopped(self):
        return [pid for pid, sig in self.sent if sig == signal.SIGTERM]


def write_janitor(name, body):
    path = SANDBOX / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


write_janitor("janitor-free.sh", 'echo CLAIMS')
write_janitor("janitor-live.sh", 'printf "CLAIMS\\nLIVE\\tid=x\\n"')


def tree(w, sid, root=7000010, age=2 * 86400, root_command="/bin/zsh -c source /Users/x/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'cd /w && npx next dev --port 4165'"):
    """The leftover shape of 2026-11-18: a wrapper shell, an npm exec, a node child; the id is on the
    root and the node child (a root without its own id takes no owner from a child)."""
    w.proc(root, 1, age, root_command, sid)
    w.proc(root + 1, root, age, "npm exec next dev --port 4165")
    w.proc(root + 2, root + 1, age, "node /w/node_modules/.bin/next dev --port 4165", sid)
    return root


# 1. A dead owner's whole tree is stopped, children first, with SIGTERM only.
w = World(); w.transcript(DEAD, 2 * 86400); tree(w, DEAD)
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], f"dead owner: the tree is stopped children first (got {w.stopped()})")
check(all(sig == signal.SIGTERM for _, sig in w.sent), "dead owner: SIGTERM only, never SIGKILL")
check("STOPPED pid=7000010" in w.out, "dead owner: one STOPPED line per tree")
check(DEAD[:8] in w.out and DEAD not in w.out, "dead owner: the line names the session by its first 8 characters")

# 2. A live owner is kept: registry pid alive, daemon roster, state file.
w = World(); w.session(7000100, LIVE); w.transcript(LIVE, 5 * 86400); tree(w, LIVE)
w.run()
check(w.sent == [] and "KEEP(owner-live)" in w.out, "live owner (session registry): kept")
w = World(); w.transcript(DAEMON, 5 * 86400); tree(w, DAEMON)
w.proc(7000200, 1, 86400, "/x/claude bg-spare --bg-spare /tmp/x.sock")
w.roster = {"abcdef12": {"pid": 7000200, "sessionId": DAEMON, "replPid": 7000201}}
w.run()
check(w.sent == [] and "KEEP(owner-live)" in w.out, "live owner (daemon roster, pid alive): kept")
w = World(); w.transcript(DAEMON, 5 * 86400); tree(w, DAEMON)
w.roster = {"abcdef12": {"pid": 7000200, "sessionId": DAEMON}}   # roster names it, its pid is gone
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], "a roster entry whose pids are dead does not keep a tree")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(HOME / ".claude/daemon/roster.json").write_text("{not json")
w.write(); w.sent = []
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    try:
        opr.reap(apply=True, now=NOW, send=lambda p, s: w.sent.append((p, s)), sleep=lambda s: None, home=HOME,
                 alive=lambda pid: pid in w.alive, self_pid=7999999)
    except RuntimeError:
        pass
check(w.sent == [], "an unreadable roster means liveness is unknown: nothing is stopped")

# 3. Unknown owners are kept, and said so.
w = World(); tree(w, None)
w.run()
check(w.sent == [] and "KEEP(unknown-owner)" in w.out, "no environment id, no scratchpad, no marker: kept as unknown-owner")
w = World(); tree(w, NOREC)   # an id nothing on this host has a record of
w.run()
check(w.sent == [] and "KEEP(unknown-owner)" in w.out, "an id with no transcript or job record: kept as unknown-owner")
w = World(); w.transcript(FRESH, 5 * MIN); tree(w, FRESH)
w.run()
check(w.sent == [] and "KEEP(owner-recent)" in w.out, "a transcript written minutes ago: kept")
w = World(); w.transcript(DEAD, 5 * 86400); w.transcript(LIVE, 5 * 86400); w.session(7000100, LIVE)
tree(w, DEAD); w.env[7000011] += f" CLAUDE_CODE_SESSION_ID={LIVE}"
w.run()
check(w.sent == [] , "two owners in one tree, one live: kept")

# 4. The owner by scratchpad path in argv, and by the worktree's marker.
pad = "/private/tmp/claude-501/-Users-x-GitHub-y/%s/scratchpad/p.sh"
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000020, 1, 86400, "/bin/zsh -c until grep -q fetched " + pad % DEAD + "; do sleep 5; done")
w.run()
check(w.stopped() == [7000020], "owner from a scratchpad path in argv (no environment id): dead, stopped")
w = World(); w.session(7000100, LIVE); w.transcript(LIVE, 5 * 86400)
w.proc(7000020, 1, 86400, "/bin/zsh -c until grep -q fetched " + pad % LIVE + "; do sleep 5; done")
w.run()
check(w.sent == [] and "KEEP(owner-live)" in w.out, "owner from a scratchpad path in argv, live: kept")

repo = SANDBOX / "repo"
subprocess.run(["git", "init", "-q", str(repo)], check=True)
subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"], check=True)
wt = SANDBOX / "wt"
subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "b", str(wt)], check=True)
gitdir = subprocess.run(["git", "-C", str(wt), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True, check=True).stdout.strip()
Path(gitdir, "claude-task-worktree").write_text(DEAD + "\n")
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000030, 1, 86400, "/usr/local/bin/python3 -m http.server 8790")
(FAKE / "cwd.7000030").write_text(str(wt))
w.run()
check(w.stopped() == [7000030], "owner from the worktree's task marker, no live claim: dead, stopped")
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000030, 1, 86400, "/usr/local/bin/python3 -m http.server 8790")
(FAKE / "cwd.7000030").write_text(str(wt))
w.run(janitor=str(SANDBOX / "janitor-live.sh"))
check(w.sent == [] and "KEEP(owner-claimed)" in w.out, "the marker's creator is dead but a live session claims the worktree: kept")

# 5. A live session's own Bash-tool shell that waits.
snap = "/bin/zsh -c source /Users/x/.claude/shell-snapshots/snapshot-zsh-9.sh && setopt NO_EXTENDED_GLOB && eval '%s' < /dev/null"
loop = "until gh run view 1 | grep -q completed; do sleep 30; done"
tight = 'until grep -q "" /dev/null; do :; done'


def shell(w, pid, age, body, parent=7000100, sid=LIVE):
    w.proc(pid, parent, age, snap % body, sid)


w = World(); w.session(7000100, LIVE)
shell(w, 7000040, 25 * HOUR, loop); shell(w, 7000041, 2 * MIN, loop)
shell(w, 7000042, 25 * HOUR, "npm test -- --watchAll=false")        # long, but not a wait loop
shell(w, 7000043, 23 * HOUR, loop)                                  # inside the bound
shell(w, 7000044, 11 * MIN, tight); shell(w, 7000045, 2 * MIN, tight)
shell(w, 7000046, 11 * MIN, loop)                                  # sleeps: the 24 h bound applies
shell(w, 7000047, 11 * MIN, "while true; do\\012  :\\012done")   # ps shows a newline as \012
w.proc(7000048, 7000040, 25 * HOUR, "sleep 30")
w.run()
check(sorted(w.stopped()) == [7000040, 7000044, 7000047, 7000048],
      f"wait loops over their bound are stopped (got {sorted(w.stopped())})")
check(7000041 not in w.stopped() and 7000045 not in w.stopped(), "a 2-minute-old wait loop is kept, tight or not")
check(7000042 not in w.stopped() and 7000043 not in w.stopped() and 7000046 not in w.stopped(),
      "a long non-loop, a loop inside 24 h and a sleeping loop of 11 minutes are kept")
import inspect
check(inspect.signature(opr.reap).parameters["loop_hours"].default == 24 and "--loop-hours\", type=float, default=24" in Path(SOURCE).read_text(),
      "the wait-loop bound defaults to 24 hours, in reap and on the command line")
check(w.stopped().index(7000048) < w.stopped().index(7000040), "the loop's child goes before the loop")
check(7000100 not in w.stopped(), "the session's own claude process is never signalled")
w.run(loop_hours=30)
check(7000040 not in w.stopped(), "the bound is configurable: a 25 h loop is kept under a 30 h bound")
w = World(); w.session(7000100, LIVE); w.proc(7000101, 1, 86400, "/bin/zsh -c x", None)
shell(w, 7000049, 25 * HOUR, loop, parent=7000101)                  # parent is not a claude process
w.run()
check(7000049 not in w.stopped(), "a snapshot shell whose parent is not the live session's claude process is not judged as a tool shell")
w = World(); w.session(7000100, LIVE); shell(w, 7000049, 25 * HOUR, loop, sid=DEAD2)
w.run()
check(7000049 not in w.stopped(), "a tool shell whose own session id differs from its parent's is kept")

# 5b. A loop that already ended is not a stuck loop: a long-lived child keeps the shell.
started = "npm run dev & " + loop + "; wait"
w = World(); w.session(7000100, LIVE)
shell(w, 7000060, 25 * HOUR, started); w.proc(7000061, 7000060, 2 * HOUR, "node server.js")
w.run()
check(w.sent == [] and "KEEP(long-child)" in w.out, "a wait loop shell with a 2 h old node child is kept as long-child")
w = World(); w.session(7000100, LIVE)
shell(w, 7000060, 25 * HOUR, loop); w.proc(7000061, 7000060, 20, "sleep 30")
w.run()
check(sorted(w.stopped()) == [7000060, 7000061], "a 20 s old sleep child does not keep a stuck loop")
w = World(); w.session(7000100, LIVE)
shell(w, 7000060, 25 * HOUR, loop); w.proc(7000061, 7000060, 25 * HOUR, "tail -f /tmp/log")
w.run()
check(sorted(w.stopped()) == [7000060, 7000061], "a 25 h old tail child does not keep a stuck loop")
w = World(); w.session(7000100, LIVE)
shell(w, 7000060, 25 * HOUR, loop); w.proc(7000061, 7000060, 2 * HOUR, "sleep 30")
w.run()
check(sorted(w.stopped()) == [7000060, 7000061], "a sleep child is never long-lived, whatever its age")
w = World(); w.session(7000100, LIVE)
shell(w, 7000060, 25 * HOUR, loop); w.proc(7000061, 7000060, 2 * HOUR, "node server.js")
w.write()
# a start time that cannot be read counts as long-lived
table = (FAKE / "ps.table").read_text().replace(lstart(2 * HOUR), "Xxx Xxx 99 99:99:99 9999")
(FAKE / "ps.table").write_text(table)
buf = io.StringIO(); w.sent = []
with contextlib.redirect_stdout(buf):
    opr.reap(apply=True, now=NOW, send=lambda p, s: w.sent.append((p, s)), sleep=lambda s: None, home=HOME,
             alive=lambda pid: pid in w.alive, self_pid=7999999, janitor=str(SANDBOX / "janitor-free.sh"))
check(w.sent == [], "a child whose start time cannot be read counts as long-lived")
w = World(); w.session(7000100, LIVE)
shell(w, 7000062, 11 * MIN, tight)
w.run()
check(w.stopped() == [7000062], "a spin loop with no child still gets the verdict")
w = World(); w.session(7000100, LIVE)
shell(w, 7000062, 11 * MIN, "until pg_isready -h localhost; do :; done && go run main.go"); w.proc(7000063, 7000062, 2 * HOUR, "node server.js")
w.run()
check(w.sent == [] and "KEEP(long-child)" in w.out, "a spin-shaped line whose loop ended and runs a 2 h old child is kept as long-child")

# 5c. Verdict 2 applies the lease and serving keeps of verdict 1, spin or not.
for body, age, what in ((loop, 25 * HOUR, "wait loop"), (tight, 11 * MIN, "spin loop")):
    w = World(); w.session(7000100, LIVE)
    shell(w, 7000070, age, body)
    (HOME / ".cache/stima-api/resource-locks/leases/x.abc.lease").write_text(json.dumps(
        {"resource": "next", "detached": True, "owner_pid": 7000070, "started": NOW - 100, "ttl": None, "worktree": "/w"}))
    w.run()
    check(w.sent == [] and "KEEP(lease)" in w.out, f"a {what} shell holding a live lease is kept")
    w = World(); w.session(7000100, LIVE)
    shell(w, 7000070, age, body)
    (FAKE / "lsof.listen").write_text("p7000070\nn*:4165\n")
    (FAKE / "lsof.established").write_text("n127.0.0.1:55555->127.0.0.1:4165\n")
    w.run()
    check(w.sent == [] and "KEEP(serving)" in w.out, f"a {what} shell listening with a connection is kept")

# 5d. The log carries the tool's name, and a tool shell's eval text with credentials masked.
w = World(); w.session(7000100, LIVE)
jwt, bearer, urlpw, flagpw = v("eyJ", "abc.", "def.", "ghi"), v("abc", "123", "tok"), v("pw", "0rd"), v("hun", "ter2")
shell(w, 7000071, 25 * HOUR, f"until curl --token {jwt} -s x; do sleep 5; done")
shell(w, 7000072, 25 * HOUR, 'until curl -H "Authorization: %s %s" x; do sleep 5; done' % (v("Bea", "rer"), bearer))
shell(w, 7000073, 25 * HOUR, "until psql %s -c x; do sleep 5; done" % v("postgres", ":/", "/dbuser", ":", urlpw, "@", "host/db"))
w.proc(7000074, 1, 3 * 86400, f"/usr/bin/python3 -m http.server 8790 --password {flagpw}", DEAD)
w.transcript(DEAD, 5 * 86400)
w.run(apply=False)
check(all(secret not in w.out for secret in (jwt[:6], bearer, urlpw, flagpw)),
      "the log carries no --token value, Bearer token, URL password or --password value")
check("until curl" in w.out and "until psql" in w.out and "zsh eval 'until" in w.out and "cmd='python3'" in w.out,
      "a tool shell logs its basename and the start of its eval text; any other process only its basename")

# 5e0. Credentials in a prefixed environment variable, a header, -u, whatever the form.
for template, secret in (("OPENAI_API_KEY=%s python3 x.py", v("sk-", "FAKE", "-abc", "123")),
                         ("GITHUB_TOKEN=%s gh pr list", v("ghp", "_FAKE", "AAAA")),
                         ("PGPASSWORD=%s psql -h db", v("fake", "hunter2")),
                         ("STRIPE_SECRET_KEY=%s node a.js", v("sk", "_test", "_FAKEx")),
                         ('curl -H "x-api-key: %s" x', v("FAKE", "VALUE1")),
                         ('curl -H "Authorization: ' + v("Bas", "ic") + ' %s" x', v("ZmFr", "ZTpm", "YWtl")),
                         ("curl -u fakeuser:%s x", v("fake", "pass", "123")),
                         ("curl --token %s x", v("FAKE", "eyJ1")), ("run key=%s x", v("FAKE", "KEY9")),
                         ('curl -H "Authorization: ' + v("Bea", "rer") + ' %s" x', v("FAKE", "BEARER7")),
                         ("psql " + v("postgres", ":/", "/fakeu", ":") + "%s" + v("@", "host/db"), v("fake", "pw5"))):
    body = template % secret
    text = opr.describe(snap % body)
    check(secret not in text and "<masked>" in text and text.startswith("zsh eval '"), f"masked in the log: {body.split()[0]} ... {secret[:6]}")
check("fakeuser" in opr.describe(snap % ("curl -u fakeuser:%s x" % v("fake", "pass", "123"))), "the user of -u user:pass stays, the password goes")

# 5f. A root without an id of its own takes no owner from a child; a framework python root is python3.
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000092, 1, 3 * 86400, "/usr/local/bin/node /x/shared-server.js"); w.proc(7000093, 7000092, 3 * 86400, "/x/helper", DEAD)
w.run()
check(w.sent == [] and "KEEP(unknown-owner)" in w.out, "a shaped root with no id of its own is not judged by a child's dead id")
# A child's id never proves the owner dead, but a live one anywhere in the tree keeps it.
w = World(); w.session(7000100, LIVE); w.transcript(LIVE, 5 * 86400); w.transcript(DEAD, 5 * 86400)
w.proc(7000094, 1, 3 * 86400, "/usr/bin/python3 " + pad % DEAD + "/broker.py"); w.proc(7000095, 7000094, 3 * 86400, "/x/helper", LIVE)
w.run()
check(w.sent == [] and "KEEP(owner-live)" in w.out, "a root with a dead scratchpad owner and a child of a live session: kept")
py = "/opt/homebrew/Cellar/python@3.14/3.14.3_1/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000094, 1, 3 * 86400, py + " -m http.server 8790", DEAD)
w.run(apply=False)
check("CANDIDATE pid=7000094" in w.out and "cmd='python3'" in w.out, "a Homebrew framework Python root is judged and printed as python3")

# 5g. A cwd probe that fails keeps the tree; a claim probe that times out keeps it too.
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(FAKE / "cwd.7000010.fail").write_text("")
w.run()
check(w.sent == [] and "KEEP(probe-failed)" in w.out, "a dead-owner root whose working directory cannot be read is kept")
write_janitor("janitor-slow.sh", 'sleep 4; echo CLAIMS')
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(FAKE / "cwd.7000010").write_text(str(wt))
w.run(janitor=str(SANDBOX / "janitor-slow.sh"), claim_timeout=1)
check(w.sent == [] and "KEEP(owner-claimed)" in w.out, "a claim probe that times out reads as claimed: the tree is kept")
check(inspect.signature(opr.reap).parameters["claim_timeout"].default == 120, "the claim probe's default timeout is 120 s, under the janitor's 600 s bound")

# 5e. Launchd jobs, whatever their label; unowned leases; a shell and an unshaped root.
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000080, 1, 3 * 86400, "node /x/chrome-launcher.js"); w.proc(7000081, 7000080, 3 * 86400, "node /x/h.js", DEAD)
(FAKE / "launchctl.out").write_text("PID\tStatus\tLabel\n7000080\t0\tapplication.com.google.Chrome.1\n")
w.run()
check(w.sent == [] and "KEEP(protected: launchd job application.com.google.Chrome.1)" in w.out,
      "a tree whose root is a launchd job of any label is kept, the reason naming the label")
lease = HOME / ".cache/stima-api/resource-locks/leases/x.abc.lease"
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
lease.write_text(json.dumps({"resource": "next", "detached": True, "owner_pid": None, "ttl": 3600, "started": NOW - 100}))
w.run()
check(w.sent == [] and "KEEP(lease)" in w.out, "a live lease with no owner pid, inside its ttl, keeps every dead-owner tree")
lease.write_text(json.dumps({"resource": "next", "detached": True, "owner_pid": None, "ttl": 3600, "started": NOW - 7200}))
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], "the same lease past its ttl does not")
w = World(); w.transcript(DEAD, 5 * 86400)
w.proc(7000090, 1, 3 * 86400, "/usr/libexec/shared-helper --daemon"); w.proc(7000091, 7000090, 3 * 86400, "/x/native-host", DEAD)
w.run()
check(w.sent == [] and "7000090" not in w.out, "a root that is not shaped like a Claude-started tree is not judged and prints nothing")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(FAKE / "cwd.7000010").write_text(str(wt))
w.run(janitor=str(SANDBOX / "janitor-live.sh"))
check(w.sent == [] and "KEEP(owner-claimed)" in w.out, "a dead environment owner whose root runs in a worktree a live session claims: kept")
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], "the same worktree with no claim: stopped")

# 6. Protected families, kept even when the owner is dead and when it cannot be resolved.
FAMILIES = {
    "tmux server": ("tmux: server", None),
    "ci runner (launchd label)": ("/bin/bash /opt/x/run-loop.sh", "tech.stima.ci-runner-macos.2"),
    "gce-jit-broker (launchd label)": ("/bin/bash /x/y.sh", "tech.stima.gce-jit-broker.main"),
    "gce-jit-broker (command)": ("/bin/bash /w/ops/ci-runner/gce-jit-broker.sh", None),
    "Runner.Listener": ("/x/actions-runner/bin/Runner.Listener run", None),
    "docker": ("/Applications/Docker.app/Contents/MacOS/com.docker.backend", None),
    "docker CLI": ("docker compose up", None),
    "OrbStack": ("/Applications/OrbStack.app/Contents/MacOS/OrbStack Helper", None),
    "claude daemon": ("/Users/x/.local/bin/claude daemon run --origin transient", None),
    "bg-pty-host": ("/Users/x/.local/bin/claude bg-pty-host --sock /tmp/x", None),
}
for name, (command, label) in FAMILIES.items():
    for sid in (DEAD, None):
        w = World(); w.transcript(DEAD, 5 * 86400)
        w.proc(7000050, 1, 3 * 86400, command, sid)
        w.proc(7000051, 7000050, 3 * 86400, "/bin/sleep 1", sid)
        if label:
            (FAKE / "launchctl.out").write_text(f"PID\tStatus\tLabel\n7000050\t0\t{label}\n")
        w.run()
        check(w.sent == [], f"protected family kept ({name}, owner {'dead' if sid else 'unresolved'})")
w = World(); w.transcript(DEAD, 5 * 86400); w.transcript(DAEMON, 5 * 86400)
w.proc(7000050, 1, 3 * 86400, "/x/helper --serve", DEAD)
w.roster = {"abcdef12": {"pid": 7000050, "sessionId": DAEMON}}
w.run()
check(w.sent == [], "a pid the roster lists as live is kept whatever its environment says")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
w.run(self_pid=7000011)
check(w.sent == [], "the reaper's own process tree is kept")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
w.run(keep_pids={7000011})
check(w.sent == [], "a never-kill pid inside the tree keeps the whole tree")

# 7. A detached lease and a connected server keep a tree.
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(HOME / ".cache/stima-api/resource-locks/leases/next.abc.lease").write_text(json.dumps(
    {"resource": "next", "detached": True, "owner_pid": 7000012, "started": NOW - 100, "ttl": None, "worktree": "/w"}))
w.run()
check(w.sent == [] and "KEEP(lease)" in w.out, "a live detached lease whose owner pid is in the tree keeps it")
w.alive.discard(7000012)
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], "the same lease with a dead owner pid does not")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
(FAKE / "lsof.listen").write_text("p7000012\nn*:4165\n")
(FAKE / "lsof.established").write_text("n127.0.0.1:55555->127.0.0.1:4165\n")
w.run()
check(w.sent == [] and "KEEP(serving)" in w.out, "a tree something is connected to is kept as serving")
(FAKE / "lsof.established").write_text("n127.0.0.1:443->127.0.0.1:55555\n")
w.run()
check(w.stopped() == [7000012, 7000011, 7000010], "a listening tree nothing is connected to goes")
(FAKE / "lsof.established").write_text("")
w.run()
check(w.sent == [], "connections that cannot be read keep the tree")

# 8. Report mode signals nothing; the environment never reaches the log.
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
w.env[7000012] += f" API_TOKEN={SECRET}"
w.run(apply=False)
check(w.sent == [] and "CANDIDATE pid=7000010" in w.out, "report mode lists the candidate and sends no signal")
check(SECRET not in w.out and "CLAUDE_CODE_SESSION_ID" not in w.out and DEAD not in w.out, "the environment is never written to the log")
w.run(apply=True)
check(SECRET not in w.out and "CLAUDE_CODE_SESSION_ID" not in w.out, "nor in apply mode")
w.write()
cli = subprocess.run([sys.executable, "-I", SOURCE, "report"], capture_output=True, text=True, timeout=120,
                     env={**os.environ, "HOME": str(HOME)})
check(cli.returncode == 0 and "CANDIDATE pid=7000010" in cli.stdout and SECRET not in cli.stdout + cli.stderr,
      f"the command line in report mode lists it and exits 0 (rc={cli.returncode})")
check("orphan processes:" in cli.stdout.splitlines()[-1], "one summary line per run")

# 9. A survivor is reported, not killed; a process that exits is not.
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
w.run()
check("SURVIVOR pid=7000012" in w.out and all(sig == signal.SIGTERM for _, sig in w.sent), "a process still there after the wait is reported as a survivor, never killed")
w.write()


def send_and_exit(pid, sig):
    w.sent.append((pid, sig))
    w.rows.pop(pid, None); w.env.pop(pid, None)
    w.write()


buf = io.StringIO()
w.sent = []
with contextlib.redirect_stdout(buf):
    opr.reap(apply=True, now=NOW, send=send_and_exit, sleep=lambda s: None, home=HOME,
             alive=lambda pid: pid in w.alive, self_pid=7999999, janitor=str(SANDBOX / "janitor-free.sh"))
check("SURVIVOR" not in buf.getvalue() and len(w.sent) == 3, "processes that exited are not reported as survivors")

# 10. A reused pid is not signalled: the start time must still match at the recheck.
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, DEAD)
w.write(); w.sent = []
calls = {"n": 0}
real_processes = opr.processes


def drifting():
    rows = real_processes()
    calls["n"] += 1
    if calls["n"] > 2 and rows and 7000011 in rows:
        row = list(rows[7000011]); row[3] = "Mon Jan 01 00:00:00 2001"; rows[7000011] = tuple(row)
    return rows


opr.processes = drifting
with contextlib.redirect_stdout(io.StringIO()):
    opr.reap(apply=True, now=NOW, send=lambda p, s: w.sent.append((p, s)), sleep=lambda s: None, home=HOME,
             alive=lambda pid: pid in w.alive, self_pid=7999999, janitor=str(SANDBOX / "janitor-free.sh"))
opr.processes = real_processes
check(7000011 not in [p for p, _ in w.sent], "a pid whose start time changed since the scan is not signalled")

# 11. The age bound (stima-api#12429): what a tree must do past its class's bound, in shadow and in apply.
import re

STEP = ("/bin/bash -c set -euo pipefail\\012desc=\"main run ${GITHUB_RUN_ID}\"\\012echo ::error title=x::y\\012"
        "instabox snapshot ls --json")
RUN_ENV = "GITHUB_RUN_ID=9001 GITHUB_REPOSITORY=theQuert/stima-api"
SUMMARY = re.compile(r"^age-bound: would=(\d+) stopped=(\d+) unclassified=(\d+) kept-past-bound=(\d+) oldest=(\d+)h$", re.M)


def summary(w):
    found = SUMMARY.findall(w.out)
    check(len(found) == 1 and w.out.rstrip("\n").splitlines()[-1].startswith("age-bound:"),
          f"the pass ends with exactly one age-bound line (got {found})")
    return tuple(int(x) for x in found[0]) if found else None


def gh_status(run, status):
    (FAKE / f"gh.{run}").write_text(status)


def no_bound_text(out):
    return out.replace("age-bound: would=", "")


def step_world(age=7 * HOUR, run_env=RUN_ENV, sid=LIVE, command=STEP, transcript_age=5 * MIN):
    w = World(); w.session(7000100, sid, name="ci"); w.transcript(sid, transcript_age)
    w.proc(7000300, 1, age, command, sid, extra_env=run_env)
    w.proc(7000301, 7000300, age, "sleep 0.2")
    return w


# 11a. A workflow step (a1): 360 minutes, kept while its run is in progress.
w = step_world(); gh_status(9001, "completed")
w.run(apply=False, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(workflow-step age=7h bound=6h signal=none run=9001 status=completed) pid=7000300" in w.out,
      "a step past 6 h whose run is completed: WOULD-REAP naming class, age, bound, signal and run")
check("KEEP(owner-live)" not in w.out and "stopped=0/0 kept=" in w.out, "in shadow it is kept, and the pass says 0 stopped")
check(summary(w) == (1, 0, 0, 0, 7), "the summary counts it: would=1 stopped=0 unclassified=0 kept-past-bound=0 oldest=7h")
check("theQuert/stima-api" in (FAKE / "gh.calls").read_text() and "-R" in (FAKE / "gh.calls").read_text(), "the run is read with gh run view in its own repository")
w.run(apply=True, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(workflow-step" in w.out, "age-bound shadow in an apply pass of the older verdicts still stops nothing")
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000301, 7000300] and all(sig == signal.SIGTERM for _, sig in w.sent), f"apply: the step's tree is stopped children first, SIGTERM only (got {w.sent})")
check("STOPPED pid=7000300" in w.out and "age-bound workflow-step age=7h bound=6h" in w.out, "the stop is logged with its class, age and bound")
check(summary(w) == (1, 1, 0, 0, 7), "the summary counts the stop")
w.run(apply=False, age_bound="apply")
check(w.sent == [] and "WOULD-REAP(workflow-step" in w.out, "a report pass (CC_DJ_ORPHAN_PROC_REAP=report) stops nothing whatever the age-bound mode")
w = step_world(); gh_status(9001, "in_progress")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "WOULD-REAP" not in w.out and "KEEP(owner-live)" in w.out and "signal=run-in_progress run=9001" in w.out,
      "a step whose run is in_progress is kept, the line naming the live signal")
check(summary(w) == (0, 0, 0, 1, 7), "kept past its bound by a live run: counted as kept-past-bound, and as the oldest")
w = step_world(); w.run(apply=True, age_bound="apply")   # no fake/gh.9001: gh run view fails
check(w.sent == [] and "signal=probe-failed:gh-run-view" in w.out and "WOULD-REAP" not in w.out, "gh run view failing keeps the step as probe-failed, never idle")
w = step_world(age=5 * HOUR); gh_status(9001, "completed")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "KEEP(owner-live) pid=7000300" in w.out and "age-bound" not in no_bound_text(w.out),
      "a step inside its 6 h bound is kept exactly as before")
# F4: script text alone ($GITHUB_*, ::error) is no Actions evidence: such a tree is an owner-live tree (72 h).
w = step_world(run_env=""); w.run(apply=True, age_bound="apply")
check(w.sent == [] and "workflow-step" not in w.out and "KEEP(owner-live) pid=7000300" in w.out,
      "F4: script text alone, env readable and no run id: not a workflow step, kept inside the 72 h bound")
w = step_world(run_env="GITHUB_ACTIONS=true", transcript_age=2 * 86400); w.run(apply=False, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(workflow-step age=7h bound=6h signal=none run=none) pid=7000300" in w.out,
      "GITHUB_ACTIONS=true in a readable environment, no run id, owner quiet 2 days: WOULD-REAP(workflow-step ... signal=none run=none)")
w = step_world(run_env="GITHUB_ACTIONS=true", transcript_age=2 * 86400); w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000301, 7000300] and "run=none" in w.out, "the same in apply: no run can be live, so it is stopped")
w = step_world(run_env="GITHUB_ACTIONS=true"); w.run(apply=True, age_bound="apply")
check(w.sent == [] and "class=workflow-step age=7h bound=6h signal=owner-transcript-0h run=none" in w.out,
      "D2: a step with no run id is kept by its owner's transcript written within 24 h, as an owner-live tree is")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * MIN)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c ./run-tests.sh", None); w.proc(7000301, 7000300, 7 * HOUR, "sleep 1", LIVE)
(FAKE / "cwd.7000300").write_text("/Users/x/ci-runner-macos/slot1/_work/stima-api/stima-api")
w.env[7000300] = ""
real_write = w.write


def unreadable_root():
    real_write()
    lines = [line if not line.startswith("7000300 ") else "7000300 /bin/bash -c ./run-tests.sh" for line in (FAKE / "ps.env").read_text().splitlines()]
    (FAKE / "ps.env").write_text("\n".join(lines) + "\n")


w.write = unreadable_root
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=probe-failed:environment" in w.out and "WOULD-REAP" not in w.out, "a runner step whose environment cannot be read is kept as probe-failed")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 2 * 86400)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c ./run-tests.sh", LIVE); (FAKE / "cwd.7000300").write_text("/Users/x/ci-runner-macos/slot1/_work/stima-api/stima-api")
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000300] and "workflow-step" in w.out and "run=none" in w.out, "a runner _work working directory marks a step too")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * MIN)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c ./run-tests.sh", LIVE); (FAKE / "cwd.7000300").write_text("/Users/x/notes/_work/drafts")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "workflow-step" not in w.out, "F4: a working directory that merely contains /_work/ marks no step")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * MIN)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c ./run-tests.sh", LIVE)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "WOULD-REAP(workflow-step" not in w.out, "an ordinary live tree of 7 h is no workflow step and inside the 72 h bound")


# 11b. Any other owner-live tree (a3): 72 h, kept by a transcript within 24 h or by CPU time grown 10 s in 24 h.
def live_tree(transcript_age=5 * 86400, age=80 * HOUR, name="ci"):
    w = World(); w.session(7000100, LIVE, name=name); w.transcript(LIVE, transcript_age)
    tree(w, LIVE, age=age)
    return w


def sample_day(w, **kw):
    """Shadow passes 24, 18, 12 and 6 h before NOW, as the hourly janitor leaves samples no more than 6 h apart."""
    for back in (24, 18, 12, 6):
        w.run(apply=False, age_bound="shadow", now=NOW - back * HOUR, **kw)


w = live_tree()
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=cpu-baseline-pending" in w.out and "WOULD-REAP" not in w.out,
      "no CPU sample from 24 h ago yet: kept as cpu-baseline-pending, never read as idle")
w = live_tree(); w.cpu = {7000010: "1:00.00", 7000012: "2:00.00"}
sample_day(w)
w.cpu = {7000010: "1:03.00", 7000012: "2:04.00"}
w.run(apply=False, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(owner-live-idle age=80h bound=72h signal=none" in w.out and "cpu=+7s" in w.out,
      "a 5-day-quiet transcript and 7 s of CPU in 24 h: WOULD-REAP owner-live-idle in shadow")
check(summary(w) == (1, 0, 0, 0, 80), "the summary: would=1 oldest=80h")
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000012, 7000011, 7000010] and "age-bound owner-live-idle" in w.out, "apply: the tree is stopped children first")
w = live_tree(); w.cpu = {7000010: "1:00.00"}
sample_day(w)
w.cpu = {7000010: "1:30.00"}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=cpu+30s" in w.out, "CPU time grown by 30 s since the pass 24 h earlier keeps the tree, the line naming it")
w = live_tree(transcript_age=2 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=owner-transcript-2h" in w.out, "an owner transcript written within 24 h keeps the tree")
w = live_tree(age=60 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "age-bound" not in no_bound_text(w.out), "a live tree inside 72 h is kept as before")
w = live_tree(); w.cpu = {7000010: "1:00.00"}
sample_day(w)
w.write(); (FAKE / "ps.facts").unlink()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    opr.reap(apply=True, age_bound="apply", now=NOW, send=lambda p, s: w.sent.append((p, s)), sleep=lambda s: None, home=HOME,
             alive=lambda pid: pid in w.alive, self_pid=7999999, janitor=str(SANDBOX / "janitor-free.sh"))
check(w.sent == [] and "signal=probe-failed:cpu" in buf.getvalue(), "the CPU listing failing keeps the tree as probe-failed")


# 11c. A dev server kept as serving (a2): 72 h; only an outside connection, a transcript or worktree within 24 h keeps it.
def server_tree(age=80 * HOUR, transcript_age=3 * 86400):
    w = World(); w.transcript(DEAD, transcript_age); w.job(DEAD, "api-fix"); tree(w, DEAD, age=age)
    (FAKE / "lsof.listen").write_text("p7000012\nn*:4165\n")
    w.established((7000011, "127.0.0.1:55555", "127.0.0.1:4165"), (7000012, "127.0.0.1:4165", "127.0.0.1:55555"))
    return w


w = server_tree()
w.run(apply=False, age_bound="off")
check(w.sent == [] and "KEEP(serving)" in w.out, "the fixture is a tree the existing rule keeps as serving (loopback inside the tree)")
w.run(apply=False, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(dev-server-idle age=80h bound=72h signal=none) pid=7000010" in w.out and "KEEP(serving)" not in w.out,
      "loopback between the tree's own processes does not keep it: WOULD-REAP dev-server-idle in shadow")
check(summary(w) == (1, 0, 0, 0, 80), "summary for the dev server")
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000012, 7000011, 7000010] and "age-bound dev-server-idle age=80h bound=72h" in w.out, "apply: the dev server's tree is stopped")
w = server_tree()
w.established((7000011, "127.0.0.1:55555", "127.0.0.1:4165"), (7000012, "127.0.0.1:4165", "127.0.0.1:55555"),
              (7000500, "127.0.0.1:55556", "127.0.0.1:4165"), (7000012, "127.0.0.1:4165", "127.0.0.1:55556"))
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "KEEP(serving)" in w.out and "signal=outside-connection" in w.out and "WOULD-REAP" not in w.out,
      "an ESTABLISHED connection from a process outside the tree keeps it, the line naming the signal")
w = server_tree()
w.established((7000011, "127.0.0.1:55555", "127.0.0.1:4165"), (7000012, "127.0.0.1:4165", "127.0.0.1:55555"),
              (7000012, "127.0.0.1:4165", "100.80.0.9:51000"))
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=outside-connection" in w.out, "a peer on another host (only the server's end is listed) is an outside connection")
w = server_tree()
os.unlink(FAKE / "lsof.conns")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "KEEP(serving)" in w.out and "signal=probe-failed:connections" in w.out, "connections that cannot be listed per process keep it as probe-failed")
w = server_tree(transcript_age=10 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=owner-transcript-10h" in w.out, "the owner's transcript written within 24 h keeps it")
w = server_tree()
(FAKE / "cwd.7000010").write_text(str(wt))
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=worktree-modified" in w.out, "its worktree modified within 24 h keeps it")
w = server_tree(age=60 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "KEEP(serving) pid=7000010" in w.out and "WOULD-REAP" not in w.out, "a serving tree inside 72 h is kept as before")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * 86400); tree(w, LIVE, age=80 * HOUR)
(FAKE / "lsof.listen").write_text("p7000012\nn*:4165\n")
w.established((7000011, "127.0.0.1:55555", "127.0.0.1:4165"), (7000012, "127.0.0.1:4165", "127.0.0.1:55555"))
w.cpu = {7000010: "1:00.00"}
sample_day(w)
w.run(apply=True, age_bound="apply")
check("owner-live-idle" in w.out and "dev-server-idle" not in w.out, "a live owner's tree is judged by the owner-live rule, not the dev-server one")

# 11c'. The shadow's real case (stima-api#12429): ended owner, no card, no outside connection, 387 h old: shadow names it, apply stops it.
w = server_tree(age=387 * HOUR)
w.run(apply=False, age_bound="shadow")
check(w.sent == [] and "WOULD-REAP(dev-server-idle age=387h bound=72h" in w.out, "387 h tree, shadow: kept, named WOULD-REAP(dev-server-idle ...)")
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000012, 7000011, 7000010] and all(sig == signal.SIGTERM for _, sig in w.sent)
      and "age-bound dev-server-idle age=387h bound=72h" in w.out, "387 h tree, apply: stopped with SIGTERM, children first")

# 11d. An unclassified old tree (a4) is listed and counted, never stopped.
w = World()
for i in range(3):
    w.proc(7000600 + i, 1, 100 * HOUR, f"cat /Users/x/hbterm-{i}/state/org/el_8959_watch.json")
w.proc(7000610, 1, 10 * HOUR, "cat /x/young.json")
w.proc(7000611, 1, 200 * HOUR, "/usr/libexec/something --daemon")
w.proc(7000612, 1, 200 * HOUR, "/Applications/Some.app/Contents/MacOS/Some"); w.proc(7000613, 1, 200 * HOUR, "tmux: server")
w.proc(7000614, 1, 200 * HOUR, "cat /x/launchd-job.json"); (FAKE / "launchctl.out").write_text("PID\tStatus\tLabel\n7000614\t0\tcom.x.job\n")
w.proc(7000615, 1, 200 * HOUR, "cat /x/another-user.json"); w.uid[7000615] = os.getuid() + 1
w.run(apply=True, age_bound="apply")
listed = [line for line in w.out.splitlines() if line.startswith("LIST(unclassified-old")]
check(w.sent == [] and len(listed) == 3 and all("age=100h cmd='cat')" in line for line in listed) and "pid=7000600" in listed[0],
      f"three old cat readers are listed as unclassified-old and nothing is stopped (got {listed})")
check(summary(w) == (0, 0, 3, 0, 100), "the summary counts them: unclassified=3 oldest=100h")
check("7000610" not in w.out and "7000611" not in w.out and "7000612" not in w.out and "7000614" not in w.out and "7000615" not in w.out,
      "a young one, a system path, an app, a launchd job and another user's process are not listed")
w = World(); w.proc(7000600, 1, 100 * HOUR, "cat /x/a.json")
w.run(apply=True, age_bound="off")
check("unclassified-old" not in w.out and "age-bound:" not in w.out, "mode off lists nothing and prints no age-bound line")

# 11e. Leo's prohibition (#12289): sessions named AnyFast, anyfast-pricing, infra or relay-sop-N are listed only, in every mode.
for name in ("AnyFast", "anyfast-pricing", "infra", "INFRA", "relay-sop-11230", "ANYFAST", "Relay-SOP-7"):
    for mode in ("off", "shadow", "apply"):
        w = live_tree(name=name); w.cpu = {7000010: "1:00.00"}
        w.run(apply=True, age_bound=mode)
        check(w.sent == [] and f"LIST(protected: #12289 session={name} age=80h) pid=7000010" in w.out and "WOULD-REAP" not in w.out and "STOPPED" not in w.out,
              f"a live tree of session {name} is listed only (mode {mode})")
for mode in ("off", "shadow", "apply"):
    w = World(); w.transcript(DEAD, 5 * 86400); w.job(DEAD, "AnyFast"); tree(w, DEAD)
    w.run(apply=True, age_bound=mode)
    check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, f"a dead-owner tree of an AnyFast session (name from its job record) is not stopped (mode {mode})")
w = World(); w.transcript(DEAD, 5 * 86400); w.job(DEAD, "api-fix"); tree(w, DEAD)
w.run(apply=True, age_bound="shadow")
check(w.stopped() == [7000012, 7000011, 7000010] and "LIST(protected" not in w.out, "the same tree of an ordinary session is still stopped")
for name in ("relay-sop-x", "anyfast2", "my-anyfast", "infra-tools", "my-infra", "ci"):
    w = live_tree(name=name)
    w.run(apply=True, age_bound="shadow")
    check("LIST(protected" not in w.out, f"the name {name} is not one of the protected names")
w = World(); w.session(7000100, LIVE, name="AnyFast")
shell(w, 7000040, 25 * HOUR, loop)
w.run(age_bound="apply")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "a stale wait-loop shell of an AnyFast session is listed, not stopped")
w = World(); w.session(7000100, LIVE, name="ci")
shell(w, 7000040, 25 * HOUR, loop)
w.run(age_bound="apply")
check(w.stopped() == [7000040], "the same shell of another session is stopped")

# 11f. The knob, and the older verdicts unchanged inside their bounds.
check(opr.age_bound_mode(None) == "off" and opr.age_bound_mode("shadow") == "shadow", "the mode is the argument, else CC_DJ_PROC_AGE_BOUND")
saved = os.environ.pop("CC_DJ_PROC_AGE_BOUND")
check(opr.age_bound_mode(None) == "shadow", "unset, the mode is shadow")
os.environ["CC_DJ_PROC_AGE_BOUND"] = "bogus"
try:
    check(opr.age_bound_mode(None) == "shadow", "N1: an unknown mode is shadow, never a refusal")
except ValueError:
    bad("N1: an unknown mode is shadow, never a refusal")
os.environ["CC_DJ_PROC_AGE_BOUND"] = saved
try:
    check([opr.age_bound_mode(v) for v in ("Shadow", " APPLY ", "Off", "bogus", "")] == ["shadow", "apply", "off", "shadow", "shadow"],
          "N1: compared after strip and lower-case; anything but off or apply is shadow")
except ValueError:
    bad("N1: compared after strip and lower-case; anything but off or apply is shadow")
w = World(); w.transcript(DEAD, 2 * 86400); tree(w, DEAD, age=2 * 86400)
w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * 86400); tree(w, LIVE, root=7000020, age=2 * 86400)
w.run(apply=False, age_bound="off"); before = w.out
w.run(apply=False, age_bound="shadow"); after = w.out
check(after.startswith(before) and SUMMARY.fullmatch(after[len(before):].strip()) and "STOPPED" not in before,
      "inside their bounds, every older line is the same with the age bound in shadow, plus the one summary line")
w.write()
cli = subprocess.run([sys.executable, "-I", SOURCE, "report"], capture_output=True, text=True, timeout=120,
                     env={k: v for k, v in os.environ.items() if k != "CC_DJ_PROC_AGE_BOUND"} | {"HOME": str(HOME)})
check(cli.returncode == 0 and cli.stdout.splitlines()[-1].startswith("age-bound: would="), f"on the command line the age bound defaults to shadow (rc={cli.returncode})")
cli = subprocess.run([sys.executable, "-I", SOURCE, "report", "--age-bound", "off"], capture_output=True, text=True, timeout=120,
                     env={**os.environ, "HOME": str(HOME)})
check(cli.returncode == 0 and "age-bound:" not in cli.stdout, "--age-bound off prints no age-bound line")
cli = subprocess.run([sys.executable, "-I", SOURCE, "report", "--age-bound", "nonsense"], capture_output=True, text=True, timeout=120,
                     env={**os.environ, "HOME": str(HOME)})
check(cli.returncode == 0 and "age-bound mode: CC_DJ_PROC_AGE_BOUND='nonsense' read as shadow" in cli.stdout
      and cli.stdout.splitlines()[-1].startswith("age-bound: would="), "N1: an unknown --age-bound value is read as shadow, named in one line, and the pass runs")

# 11g. A signal that appears between the scan and the signal keeps the tree: the verdict is read again right before it.
w = server_tree()
real_connections = opr.dsr.connections
calls = {"n": 0}


def appearing():
    calls["n"] += 1
    found = real_connections() or []
    return found + [(7000500, "127.0.0.1:55556", "127.0.0.1:4165")] if calls["n"] > 1 else found


opr.dsr.connections = appearing
w.run(apply=True, age_bound="apply")
opr.dsr.connections = real_connections
check(w.sent == [] and "KEEP(age-bound: a signal appeared: outside-connection at the recheck) pid=7000010" in w.out and calls["n"] >= 2,
      "a connection that appears after the scan keeps the dev server: nothing is signalled")

# 12. Review repairs (stima-api#12429). A session's names outlive a /clear and the session's end; leases, outside
# clients and failed probes keep; a workflow step needs Actions evidence; the knob and the CPU samples fail safe.
OLD = "88888888-8888-4888-8888-888888888888"
NEWID = "77777777-7777-4777-8777-777777777777"
NAMES = HOME / ".cc-reaper/state/session-names.json"


def name_map():
    try:
        data = json.loads(NAMES.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("sessions"), dict) else None


def careful(w, **kw):
    """Run, and read an exception the version under test raises as a pass that printed and stopped nothing."""
    try:
        w.run(**kw)
    except (ValueError, RuntimeError, OverflowError) as error:
        w.out, w.sent = f"raised {error}", []


# 12a. F1a/F1b: the /clear shape. The registry record of one pid moves to a new id; the tree carries the old one.
for mode in ("off", "shadow", "apply"):
    w = World(); w.session(7000100, OLD, name="AnyFast"); w.transcript(OLD, 5 * 86400)
    w.run(apply=True, age_bound=mode)
    (HOME / ".claude/sessions/7000100.json").write_text(json.dumps({"pid": 7000100, "sessionId": NEWID, "kind": "interactive", "name": "AnyFast"}))
    w.env[7000100] = f"HOME=/x CLAUDE_CODE_SESSION_ID={NEWID}"; w.transcript(NEWID, 5 * MIN); tree(w, OLD)
    w.run(apply=True, age_bound=mode)
    check(w.sent == [] and "LIST(protected: #12289 session=AnyFast age=48h) pid=7000010" in w.out,
          f"F1b: after a /clear the old id keeps the name it had in the registry, and its tree is listed only (mode {mode})")
    saved_map = name_map()
    check(bool(saved_map) and saved_map.get("version") == 1 and saved_map["sessions"].get(OLD, {}).get("name") == "AnyFast"
          and saved_map["sessions"].get(NEWID, {}).get("name") == "AnyFast",
          f"F1a: the name map holds both ids, written in mode {mode}")

# 12b. F1d: a /clear with no earlier pass: the old id's transcript carries its name in a custom-title record.
w = World(); w.session(7000100, NEWID, name="AnyFast"); w.transcript(NEWID, 5 * MIN)
w.transcript(OLD, 5 * 86400, title="AnyFast"); tree(w, OLD)
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "F1d: the last custom-title record of the transcript names an id nothing else names")
w = World(); w.transcript(OLD, 5 * 86400, title="AnyFast"); w.job(OLD, "api-fix"); tree(w, OLD)
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "F1d: the transcript is read only for an id no other source names (its job record says api-fix)")
w = World(); tree(w, OLD); w.transcript(OLD, 5 * 86400, title="AnyFast")
path = HOME / ".claude/projects/-x" / f"{OLD}.jsonl"
with open(path, "a") as handle:
    handle.write(("{\"type\":\"user\",\"pad\":\"" + "x" * 1000 + "\"}\n") * 2200)
os.utime(path, (NOW - 5 * 86400, NOW - 5 * 86400))
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out,
      "C2: the whole transcript is read: a title 2.2 MB before the end still protects")

# 12c. F1a: an interactive session that ended: no registry record, no job record; the map still names it.
w = World(); w.session(7000100, OLD, name="AnyFast"); w.transcript(OLD, 5 * 86400); tree(w, OLD)
w.run(apply=True, age_bound="shadow")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "F1a: a live AnyFast tree is listed (the registry names it)")
(HOME / ".claude/sessions/7000100.json").unlink(); w.alive.discard(7000100); del w.rows[7000100]; del w.env[7000100]
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "F1a: after the session ended, the map keeps its tree listed, not stopped")

# 12d. F1c: the tmux session name alone, stripped and in any case, from the registry and then from the map.
w = World(); w.session(7000100, LIVE, name="docs-work", tmux=" Infra :@3.%3"); w.transcript(LIVE, 5 * 86400); tree(w, LIVE, age=80 * HOUR)
w.cpu = {7000010: "1:00.00"}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "LIST(protected: #12289 session=Infra age=80h)" in w.out, "F1c: a tmux session named infra protects a session whose Claude name is not protected")
(HOME / ".claude/sessions/7000100.json").unlink(); w.alive.discard(7000100); del w.rows[7000100]; del w.env[7000100]
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "LIST(protected: #12289 session=Infra" in w.out, "F1c: the map's tmux name protects it after the session ended")

# 12e. F1a: an id not seen for 90 days leaves the map; one seen 89 days ago stays, its time unchanged.
w = World(); w.transcript(OLD, 5 * 86400); tree(w, OLD); w.transcript(DEAD2, 5 * 86400); tree(w, DEAD2, root=7000020)
NAMES.parent.mkdir(parents=True, exist_ok=True)
NAMES.write_text(json.dumps({"version": 1, "sessions": {
    OLD: {"name": "AnyFast", "tmux": "", "last_seen": NOW - 91 * 86400},
    DEAD2: {"name": "AnyFast", "tmux": "", "last_seen": NOW - 89 * 86400}}}))
w.run(apply=True, age_bound="shadow")
saved_map = name_map() or {"sessions": {}}
check(w.stopped() == [7000012, 7000011, 7000010] and "LIST(protected: #12289 session=AnyFast age=48h) pid=7000020" in w.out,
      f"F1a: a name last seen 91 days ago no longer protects; one seen 89 days ago does (sent {w.stopped()})")
check(OLD not in saved_map["sessions"] and saved_map["sessions"].get(DEAD2, {}).get("last_seen") == NOW - 89 * 86400,
      "F1a: the 91-day entry is dropped from the file, the 89-day one kept as it was")

# 12f. F1a: an unreadable or foreign map is read as empty and rewritten; an entry of another shape is left out.
for text in ("{not json", "[1, 2]", json.dumps({"version": 7, "sessions": {}}), json.dumps({"version": 1, "sessions": {OLD: "AnyFast"}})):
    w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(OLD, 5 * 86400); tree(w, OLD)
    NAMES.parent.mkdir(parents=True, exist_ok=True); NAMES.write_text(text)
    w.run(apply=True, age_bound="off")
    saved_map = name_map()
    check(w.stopped() == [7000012, 7000011, 7000010] and bool(saved_map) and saved_map.get("version") == 1
          and set(saved_map["sessions"]) == {LIVE}, f"F1a: a map reading {text[:30]!r} is read as empty and rewritten")

# 12g. F1a/N2: both state files are written through a temp file named for this pid, then renamed.
replaced = []
real_replace = os.replace


def spying_replace(src, dst):
    replaced.append((str(src), str(dst)))
    return real_replace(src, dst)


w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 5 * 86400); tree(w, LIVE, age=80 * HOUR)
os.replace = spying_replace
try:
    w.run(apply=False, age_bound="shadow")
finally:
    os.replace = real_replace
pid_tmp = {Path(dst).name: Path(src).name for src, dst in replaced}
check(pid_tmp.get("session-names.json") == f"session-names.json.{os.getpid()}.tmp"
      and pid_tmp.get("age-bound-cpu.json") == f"age-bound-cpu.json.{os.getpid()}.tmp",
      f"F1a/N2: the name map and the CPU samples are written through a per-pid temp file (got {pid_tmp})")

# 12h. F1e/C1: an owner id whose name no source establishes is listed by every verdict, never stopped.
for mode in ("shadow", "apply"):
    w = World(); w.session(7000100, LIVE); w.transcript(LIVE, 5 * 86400); tree(w, LIVE, age=80 * HOUR)
    w.cpu = {7000010: "1:00.00"}
    sample_day(w)
    w.run(apply=True, age_bound=mode)
    check(w.sent == [] if mode == "shadow" else w.stopped() == [7000012, 7000011, 7000010],
          f"C1: a registry record with no name establishes the owner (no name, not protected): mode {mode} acts as for any name")
real_cap = getattr(opr.dsr, "TRANSCRIPT_READ_SECONDS", None)   # getattr: the file also runs against older sources
opr.dsr.TRANSCRIPT_READ_SECONDS = -1
try:
    for mode in ("shadow", "apply"):
        w = World(); w.roster = {"w1": {"sessionId": DAEMON, "pid": 7000150}}; w.alive.add(7000150)
        w.transcript(DAEMON, 5 * 86400); tree(w, DAEMON, age=80 * HOUR); w.cpu = {7000010: "1:00.00"}
        sample_day(w)
        w.run(apply=True, age_bound=mode)
        check(w.sent == [] and "LIST(owner-name-unknown: class=owner-live-idle age=80h bound=72h signal=none" in w.out
              and f"sessions={DAEMON[:8]}) pid=7000010" in w.out and "WOULD-REAP" not in w.out,
              f"C1/C2: a live owner only the roster knows, its transcript read past the cap: listed owner-name-unknown (mode {mode})")
    w = server_tree(); (HOME / ".claude/jobs" / DEAD[:8] / "state.json").unlink()
    w.run(apply=True, age_bound="apply")
    check(w.sent == [] and "LIST(owner-name-unknown: class=dev-server-idle" in w.out, "C1: a serving tree of a dead owner no source names, past 72 h, is listed")
    for mode in ("off", "shadow", "apply"):
        w = World(); w.transcript(DEAD, 2 * 86400); tree(w, DEAD)
        w.run(apply=True, age_bound=mode)
        check(w.sent == [] and f"LIST(owner-name-unknown: verdict=session-ended sessions={DEAD[:8]}) pid=7000010" in w.out
              and "orphan processes: stopped=0/0 kept=1 owner-name-unknown=1" in w.out,
              f"C1: the dead-owner verdict that existed before lists an owner whose name is not established (mode {mode})")
    w = World(); w.proc(7000100, 1, 3 * 86400, "/Users/x/.local/share/claude/versions/2.1.323 --resume", DAEMON)
    w.roster = {"w1": {"sessionId": DAEMON, "pid": 7000100}}
    shell(w, 7000040, 25 * HOUR, loop, sid=DAEMON); w.transcript(DAEMON, 5 * 86400)
    w.run(apply=True, age_bound="off")
    check(w.sent == [] and f"LIST(owner-name-unknown: verdict=wait-loop sessions={DAEMON[:8]}) pid=7000040" in w.out,
          "C1: the stale wait-loop verdict lists a live owner whose name is not established")
finally:
    opr.dsr.TRANSCRIPT_READ_SECONDS = real_cap
w = World(); w.transcript(DEAD, 2 * 86400); tree(w, DEAD)
w.run(apply=True, age_bound="apply")
check(w.stopped() == [7000012, 7000011, 7000010] and "owner-name-unknown" not in w.out,
      "C1: a transcript read to its end with no title establishes the owner (no name): the dead-owner verdict stops it as before")
w = World(); w.job(DEAD, ""); tree(w, DEAD)
(HOME / ".claude/jobs" / DEAD[:8] / "state.json").write_text(json.dumps({"sessionId": DEAD, "state": "done"}))
os.utime(HOME / ".claude/jobs" / DEAD[:8] / "state.json", (NOW - 5 * 86400, NOW - 5 * 86400))
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "C1: a job record with no name establishes the owner (no transcript needed)")

# 12i. F2: the lease checks come first in the age-bound path, for every class.
for kind, record in (("lease", {"owner_pid": 7000011, "ttl": None, "started": NOW - 80 * HOUR}),
                     ("unowned-lease", {"owner_pid": None, "ttl": 7 * 86400, "started": NOW - 80 * HOUR})):
    w = live_tree(); w.cpu = {7000010: "1:00.00"}
    (HOME / ".cache/stima-api/resource-locks/leases/x.lease").write_text(json.dumps(record))
    w.run(apply=False, age_bound="shadow", now=NOW - 24 * HOUR)
    w.run(apply=True, age_bound="apply")
    check(w.sent == [] and f"class=owner-live-idle age=80h bound=72h signal={kind}" in w.out,
          f"F2: an owner-live tree past 72 h is kept by a live {kind} (got {w.stopped()})")
w = step_world(); gh_status(9001, "completed")
(HOME / ".cache/stima-api/resource-locks/leases/x.lease").write_text(json.dumps({"owner_pid": 7000301, "ttl": None, "started": NOW - HOUR}))
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "class=workflow-step age=7h bound=6h signal=lease" in w.out, "F2: a workflow step holding a live lease is kept, its run completed or not")

# 12j. F3: a live owner's listening tree with a client from outside the tree connected now is used.
w = live_tree(); w.cpu = {7000010: "1:00.00"}
(FAKE / "lsof.listen").write_text("p7000012\nn*:4165\n")
w.established((7000012, "100.80.161.60:4165", "100.64.0.2:51000"))
w.run(apply=False, age_bound="shadow", now=NOW - 24 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "class=owner-live-idle age=80h bound=72h signal=outside-connection" in w.out, "F3: an outside client keeps a live owner's listening tree")
os.unlink(FAKE / "lsof.conns")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=probe-failed:connections" in w.out, "F3: a connection listing that fails keeps it")

# 12k. F4: a tree matched only by its text follows the owner-live-idle rules.
w = step_world(age=80 * HOUR, run_env="")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "class=owner-live-idle age=80h bound=72h signal=owner-transcript-0h" in w.out and "workflow-step" not in w.out,
      "F4: a text-only marker past 72 h is judged as owner-live-idle (its owner's transcript keeps it)")
watcher = "/bin/bash -c while true; do gh pr checks 1 || true; echo \"::notice ::still waiting\"; sleep 60; done"
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 2 * MIN)
w.proc(7000300, 1, 7 * HOUR, watcher, LIVE)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "workflow-step" not in w.out, "F4: a live owner's 7 h watcher that prints a GitHub annotation is no workflow step")

# 12l. F5: a LISTEN probe that fails at the recheck keeps the tree.
w = server_tree()
real_listening = opr.dsr.listening
calls = {"n": 0}


def failing_later():
    calls["n"] += 1
    return real_listening() if calls["n"] == 1 else None


opr.dsr.listening = failing_later
try:
    w.run(apply=True, age_bound="apply")
finally:
    opr.dsr.listening = real_listening
check(w.sent == [] and "KEEP(age-bound: probe-failed:listening at the recheck) pid=7000010" in w.out and calls["n"] >= 2,
      "F5: listening() answering None at the recheck keeps the server (probe-failed:listening)")

# 12m. N1: a misspelt knob is shadow: the older verdicts still run, and one line names the value read.
for value in ("bogus", "Shadow", " SHADOW "):
    w = World(); w.transcript(DEAD, 2 * 86400); tree(w, DEAD)
    careful(w, apply=True, age_bound=value)
    check(w.stopped() == [7000012, 7000011, 7000010] and f"age-bound mode: CC_DJ_PROC_AGE_BOUND={value!r} read as shadow" in w.out
          and summary(w) is not None, f"N1: CC_DJ_PROC_AGE_BOUND={value!r} runs the pass as shadow and says so")

# 12n. N2: a CPU sample that is not finite, not a number or dated after now is no sample; none of them stops a tree.
start = int(opr.dsr.started(lstart(80 * HOUR)))
KEYS = [f"{pid}-{start}" for pid in (7000010, 7000011, 7000012)]
CPU_FILE = NAMES.parent / "age-bound-cpu.json"


def cpu_file(samples, extra=None):
    """The age-bound CPU state of the one tree of live_tree(): samples are (time, cpu of the root); the children are 0."""
    trees = {f"7000010-{start}": [[t, {KEYS[0]: c, KEYS[1]: 0.0, KEYS[2]: 0.0}] for t, c in samples] + (extra or [])}
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    CPU_FILE.write_text(json.dumps({"version": 2, "trees": trees}))


for bad_value in ("Infinity", "NaN", "-Infinity"):
    w = live_tree(); w.cpu = {7000010: "50:00.00"}
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    CPU_FILE.write_text('{"version": 2, "trees": {"7000010-%d": [[%f, {"%s": %s, "%s": 0, "%s": 0}]]}}'
                        % (start, NOW - 24 * HOUR, KEYS[0], bad_value, KEYS[1], KEYS[2]))
    careful(w, apply=True, age_bound="apply")
    check(w.sent == [] and "signal=cpu-baseline-pending" in w.out, f"N2: a baseline of {bad_value} is no sample: kept as cpu-baseline-pending")
w = live_tree(); w.cpu = {7000010: "50:00.00"}
cpu_file([(NOW - h * HOUR, 3000.0) for h in (24, 18, 12, 6)], extra=[["x", {KEYS[0]: 1}], [NOW - 20 * HOUR]])
w.run(apply=False, age_bound="shadow")
check("WOULD-REAP(owner-live-idle" in w.out and "cpu=+0s/24.0h" in w.out, "N2: a malformed sample is dropped alone; the good one beside it is still the baseline")
w = live_tree(); w.cpu = {7000010: "50:00.00"}
cpu_file([], extra=[[NOW + HOUR, {KEYS[0]: 99999.0, KEYS[1]: 0.0, KEYS[2]: 0.0}]])
w.run(apply=False, age_bound="shadow")
for later in (6, 12, 18, 24):
    w.run(apply=False, age_bound="shadow", now=NOW + later * HOUR)
w.cpu = {7000010: "51:40.00"}
w.run(apply=True, age_bound="apply", now=NOW + 25 * HOUR)
check(w.sent == [] and "signal=cpu+100s" in w.out, f"N2: a sample dated after now is dropped, so it can never be the baseline later (got {w.stopped()})")

# 12o. D3: CPU is compared per process; a member missing from the CPU listing, or members that changed, keep the tree.
w = live_tree(); w.cpu = {7000010: "1:00.00", 7000011: "0:30.00"}
sample_day(w)
w.no_facts = {7000012}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=probe-failed:cpu" in w.out,
      f"D3 (f2): a member in the process table but missing from the CPU listing is a failed probe that keeps (got {w.stopped()})")
w = live_tree(); w.no_facts = {7000010}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=probe-failed:cpu" in w.out, "N3: the root missing from the listing is no sample")
w = live_tree(); w.cpu = {7000010: "0:01.00", 7000012: "10:00.00"}
sample_day(w)
del w.rows[7000012]; del w.env[7000012]; w.alive.discard(7000012)
w.proc(7000013, 7000011, HOUR, "node worker.js"); w.cpu = {7000010: "0:02.00", 7000013: "0:03.00"}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=cpu-members-changed" in w.out,
      f"D3 (f1): a busy child that exited and was replaced is not read as idle: the tree's members changed (got {w.stopped()})")
w = live_tree(); w.cpu = {7000010: "1:00.00", 7000011: "1:00.00", 7000012: "1:00.00"}
sample_day(w)
w.cpu = {7000010: "1:04.00", 7000011: "1:04.00", 7000012: "1:04.00"}
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=cpu+12s" in w.out, "D3: per-process growth adds up (4 s in each of three members keeps the tree)")
check('run("ps", "-S", "-axo", "pid=,uid=,time=")' in Path(SOURCE).read_text(), "D3: the CPU listing asks ps for exited children's time (-S)")

# 12p. The summary counts the trees past their bound that a live signal keeps.
w = live_tree(transcript_age=2 * HOUR)
w.run(apply=True, age_bound="apply")
check(summary(w) == (0, 0, 0, 1, 80), "kept-past-bound counts a tree a live signal keeps past its bound")
w = live_tree()
w.run(apply=True, age_bound="apply")
check(summary(w) == (0, 0, 0, 0, 80), "a tree kept only by cpu-baseline-pending is not counted as kept by a live signal")


# 13. Second repair (stima-api#12429): no stop verdict acts on a tree whose owner's name is not established.
def raw_transcript(sid, lines, age=5 * 86400):
    path = HOME / ".claude/projects/-x" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))
    os.utime(path, (NOW - age, NOW - age))


# 13a. C2: the transcript source reads the whole file, custom-title and agent-name alike; any protected record protects.
w = World(); w.session(7000100, NEWID, name="AnyFast"); w.transcript(NEWID, 5 * MIN); tree(w, OLD)
raw_transcript(OLD, ["{}", json.dumps({"type": "agent-name", "agentName": "AnyFast", "sessionId": OLD})])
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "C2 (A3b): an agent-name record alone names the id")
w = World(); tree(w, OLD)
raw_transcript(OLD, [json.dumps({"type": "custom-title", "customTitle": "relay-sop-11230", "sessionId": OLD}),
                     json.dumps({"type": "custom-title", "customTitle": "sop-done", "sessionId": OLD})])
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=relay-sop-11230" in w.out,
      "C2: a session that ever carried a protected name stays protected, whatever its last title")
w = World(); tree(w, OLD)
raw_transcript(OLD, [json.dumps({"type": "user", "text": "x" * 5000}),
                     json.dumps({"type": "custom-title", "customTitle": "infra", "sessionId": OLD})])
saved_sizes = (getattr(opr.dsr, "TRANSCRIPT_CHUNK", None), getattr(opr.dsr, "TITLE_LINE_MAX", None))
opr.dsr.TRANSCRIPT_CHUNK, opr.dsr.TITLE_LINE_MAX = 7, 300
try:
    w.run(apply=True, age_bound="off")
finally:
    opr.dsr.TRANSCRIPT_CHUNK, opr.dsr.TITLE_LINE_MAX = saved_sizes
check(w.sent == [] and "LIST(protected: #12289 session=infra" in w.out,
      "C2: read as a stream of small chunks, a record split across chunks after a line too long to buffer is still found")
w = World(); tree(w, OLD); raw_transcript(OLD, ["{}", json.dumps({"type": "custom-title", "customTitle": "api-fix"})])
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "C2: a transcript read to its end with only other titles establishes the name: stopped as before")
reads = []
real_names = getattr(opr.dsr, "transcript_names", None)


def counting(*args, **kw):
    reads.append(args[1])
    return real_names(*args, **kw)


opr.dsr.transcript_names = counting
try:
    w = World(); w.roster = {"w1": {"sessionId": DAEMON, "pid": 7000150}}; w.alive.add(7000150)
    w.transcript(DAEMON, 5 * 86400); tree(w, DAEMON, age=10 * HOUR)
    w.run(apply=True, age_bound="apply")
finally:
    opr.dsr.transcript_names = real_names
check(w.sent == [] and reads == [] and "KEEP(owner-live)" in w.out,
      "C2: no transcript is read for a tree no verdict would stop (a live tree inside its bound)")
w = World(); tree(w, OLD); raw_transcript(OLD, [json.dumps({"type": "custom-title", "customTitle": "AnyFast"})])
NAMES.parent.mkdir(parents=True, exist_ok=True); NAMES.write_text("{lost")
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out, "C1: a corrupt name map establishes nothing; the transcript still names the id")

# 13b. C3: a member's TMUX_PANE that a live registry record names joins that record's names to the check.
w = World(); w.session(7000100, NEWID, name="pricing-batch", tmux="AnyFast:@23.%23"); w.transcript(NEWID, 5 * MIN)
w.transcript(OLD, 5 * 86400); tree(w, OLD); w.env[7000012] += " TMUX_PANE=%23"
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out,
      "C3: a /clear with no pass in between: the tree's pane is the live AnyFast pane, so it is listed")
w = World(); w.session(7000100, NEWID, name="ci", tmux="ci:@1.%23"); w.session(7000101, LIVE, name="infra", tmux="work:@2.%23")
w.transcript(OLD, 5 * 86400); tree(w, OLD); w.env[7000010] += " TMUX_PANE=%23"
w.run(apply=True, age_bound="off")
check(w.sent == [] and "LIST(protected: #12289 session=infra" in w.out, "C3: two live records naming one pane: either one's protected name protects")
w = World(); w.session(7000100, NEWID, name="ci", tmux="AnyFast:@23.%23"); w.alive.discard(7000100)
w.transcript(OLD, 5 * 86400); tree(w, OLD); w.env[7000010] += " TMUX_PANE=%23"
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "C3: a registry record whose pid is gone names no pane")
w = World(); w.session(7000100, NEWID, name="ci", tmux="AnyFast:@23.%23"); w.transcript(OLD, 5 * 86400)
tree(w, OLD, root_command="/bin/zsh -c source /Users/x/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'TMUX_PANE=%23 npx next dev'")
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "C3: TMUX_PANE in the command text, not the environment, names no pane")

# 13c. D1: a ps eww that answers with no environment for any process is a failed probe: nothing is stopped.
SCRATCH_ROOT = f"/bin/zsh -c node /private/tmp/claude-501/-x/{DEAD}/scratchpad/proxy.mjs"
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, None, root_command=SCRATCH_ROOT)
real_write = w.write


def no_environment():
    real_write()
    (FAKE / "ps.env").write_text("".join(f"{pid} {w.rows[pid][2]}\n" for pid in sorted(w.rows)))


w.write = no_environment
careful(w, apply=True, age_bound="apply")
check(w.sent == [] and "STOPPED" not in w.out, f"D1: an environment listing that shows no environment stops nothing (got {w.out[:80]!r})")
w = World(); w.transcript(DEAD, 5 * 86400); tree(w, None, root_command=SCRATCH_ROOT)
w.run(apply=True, age_bound="off")
check(w.stopped() == [7000012, 7000011, 7000010], "D1: the same tree with a readable environment is stopped as before")
check("dsr.env_failed(scan)" in Path(SOURCE).read_text() and "def env_failed" in (Path(SOURCE).parent / "dev-server-reaper.py").read_text(),
      "D1: the orphan reaper uses the dev-server reaper's check, not a copy")

# 13d. D2: Actions evidence is read only from the environment, and GITHUB_ACTIONS only as true.
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 2 * MIN)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c GITHUB_ACTIONS=false CI=1 npx vitest --watch", LIVE)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "KEEP(owner-live) pid=7000300" in w.out and "workflow-step" not in w.out, "D2 (E3): GITHUB_ACTIONS=false in the command text marks no step")
for text in ("GITHUB_ACTIONS=true", "GITHUB_RUN_ID=9001 GITHUB_REPOSITORY=theQuert/stima-api"):
    w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 2 * 86400); gh_status(9001, "completed")
    w.proc(7000300, 1, 7 * HOUR, f"/bin/bash -c {text} ./run.sh", LIVE)
    w.run(apply=True, age_bound="apply")
    check(w.sent == [] and "workflow-step" not in w.out, f"D2: {text.split('=')[0]} in the command text only marks no step")
w = World(); w.session(7000100, LIVE, name="ci"); w.transcript(LIVE, 2 * 86400)
w.proc(7000300, 1, 7 * HOUR, "/bin/bash -c ./run.sh", LIVE, extra_env="GITHUB_ACTIONS=false")
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "workflow-step" not in w.out, "D2: GITHUB_ACTIONS=false in the environment marks no step")

# 13e. N4: a number no float can hold, or a file over its size cap, is a malformed file: read as empty, rewritten.
w = live_tree(); w.cpu = {7000010: "1:00.00"}
NAMES.parent.mkdir(parents=True, exist_ok=True)
huge = "1" + "0" * 400
CPU_FILE.write_text('{"version": 2, "samples": {"7000010-%d": [[%s, 1]]}, "trees": {"7000010-%d": [[%s, {"%s": 1}]]}}'
                    % (start, huge, start, huge, KEYS[0]))
careful(w, apply=True, age_bound="apply")
check(not w.out.startswith("raised") and "signal=cpu-baseline-pending" in w.out and huge not in CPU_FILE.read_text(),
      "N4: a 400-digit time in the CPU samples is a malformed file, rewritten, not an exception every pass")
w = World(); w.transcript(OLD, 5 * 86400, title="AnyFast"); tree(w, OLD)
NAMES.parent.mkdir(parents=True, exist_ok=True)
NAMES.write_text('{"version": 1, "sessions": {"%s": {"name": "AnyFast", "tmux": "", "last_seen": %s}}}' % (OLD, huge))
careful(w, apply=True, age_bound="apply")
check(not w.out.startswith("raised") and w.sent == [] and "LIST(protected: #12289 session=AnyFast" in w.out
      and huge not in NAMES.read_text(), "N4 (A6): a 400-digit last_seen is a malformed map, rewritten; the transcript still names the id")
saved_caps = (getattr(opr, "CPU_STATE_MAX_BYTES", None), getattr(opr.dsr, "NAME_MAP_MAX_BYTES", None))
opr.CPU_STATE_MAX_BYTES, opr.dsr.NAME_MAP_MAX_BYTES = 64, 64
try:
    w = World(); w.transcript(OLD, 5 * 86400); tree(w, OLD)
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    NAMES.write_text(json.dumps({"version": 1, "sessions": {OLD: {"name": "AnyFast", "tmux": "", "last_seen": NOW - HOUR}}}))
    w.run(apply=True, age_bound="off")
finally:
    opr.CPU_STATE_MAX_BYTES, opr.dsr.NAME_MAP_MAX_BYTES = saved_caps
check(w.stopped() == [7000012, 7000011, 7000010] and OLD not in (name_map() or {"sessions": {}})["sessions"],
      "N4: a name map over its size cap is malformed: it names nothing and is rewritten")

# 13f. N6: samples more than 6 h apart do not vouch for the time between them (a forward clock jump reads the same).
w = live_tree(); w.cpu = {7000010: "1:00.00"}
w.run(apply=False, age_bound="shadow", now=NOW - 26 * HOUR)
w.run(apply=False, age_bound="shadow", now=NOW - 25 * HOUR)
w.run(apply=True, age_bound="apply")
check(w.sent == [] and "signal=cpu-sample-gap" in w.out and "WOULD-REAP" not in w.out,
      f"N6: a baseline followed by no sample for 25 h is no baseline: kept (got {w.stopped()})")

# 13g. Names are printed and matched without control, format or line-separator characters.
for raw, shown in (("Any\x07Fast", "AnyFast"), ("relay-sop-7‮", "relay-sop-7")):
    w = World(); w.transcript(DEAD, 5 * 86400); w.job(DEAD, raw); tree(w, DEAD)
    w.run(apply=True, age_bound="off")
    lines = [l for l in w.out.splitlines() if l.startswith("LIST(protected")]
    check(w.sent == [], f"nit: a name carrying {raw!r} is matched without it")
    check(any(f"session={shown} " in l for l in lines) and not any(c in w.out for c in ("\x07", "‮")),
          f"nit: it is printed as {shown!r}, no control character in the output")

print(f"{failures} failure(s)")
sys.exit(1 if failures else 0)
PY
rc=$?
echo "orphan-process-reaper tests rc=$rc"
exit "$rc"
