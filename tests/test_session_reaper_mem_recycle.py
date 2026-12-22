#!/usr/bin/env python3
"""stima-api#14336: a long-lived session grows (31 days: 3,763 MB, 2,539 MB of it compressed) and the memory lands in
swap. MEM_RECYCLE closes an idle session over MEM_RECYCLE_MIN_MB like the idle close and starts it again with
`claude --resume <id>`. It reports in shadow (the default) and acts in apply only.

Every test uses fakes: a tmux and ps that record what they are asked, a footprint reader that never calls the real
tool, an argv reader that never reads a real process.
Run: python3 -I -B tests/test_session_reaper_mem_recycle.py
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reaper = load("session_reaper_mem_recycle", ROOT / "shell" / "session-reaper.py")
NOW = 1_800_000_000.0
SOFT = ["idle:45<60min", "claim-unknown"]
SID = "11111111-aaaa-bbbb-cccc-222222222222"
SID2 = "33333333-aaaa-bbbb-cccc-444444444444"
PLAIN = ["claude", "--name", "other"]  # an argv that asks for no permission mode
# What `/usr/bin/footprint -f bytes --noCategories -p <pid>` printed for a claude pid on this host (2026-12-22).
SAMPLE = """======================================================================
claude [81576]: 64-bit    Footprint: 2988052488 B (16384 bytes per page)
======================================================================

Auxiliary data:
    phys_footprint: 2988085256 B
    phys_footprint_peak: 3477229576 B
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = dict(reaper.DEFAULTS, PROTECT="keep-*", NEVER_CLOSE="uiux* homepage*", DISPATCH_FILE="",
                        MEM_RECYCLE="apply", REAPED_DIR=str(self.d / "reaped"), CLOSED_LOG=str(self.d / "closed.md"),
                        STATE_DIR=str(self.d / "state"))

    @property
    def settings(self):
        return self.d / "settings.json"  # the person's file: absent until a test writes the default mode

    def default_mode(self, mode, extra=None):
        self.settings.write_text(json.dumps({"permissions": {"defaultMode": mode}, "env": {"TOKEN": "SECRET-SETTINGS"},
                                             **(extra or {})}))

    def session(self, **kw):
        f = self.d / f"{kw.get('tmux', 'work')}.json"
        f.write_text(json.dumps({"status": "idle", "statusUpdatedAt": 1}))
        s = {"kind": "interactive", "tmux": "work", "name": "work", "sid": SID, "pid": 4242, "start": "t0",
             "pane": "%9", "cwd": "/w", "status": "idle", "status_at": 1, "idle_min": 45, "file": str(f),
             "claims": [("o/r", "7")], "owned": [], "last_text": "x", "fg": True}
        return dict(s, **kw)

    def seen(self, *sessions, keep=SOFT):
        return [(s, list(keep), "keep") for s in sessions]


class Host:
    """A fake tmux and ps. Sessions by pane: %9 work ($3, claude 4242 under shell 500), %10 other ($4, claude 4343 under
    shell 501). /exit ends a claude, kill-session removes its session, new-session starts one (restart: up, dies,
    refused, flash). `layout` "shared": another window joins the session once claude has exited, so the close kills
    the pane only; "direct": claude is the pane's own process, so its exit takes the pane and the session with it.
    `calls` is every tmux call in order, `events` the changes in order."""

    def __init__(self, restart="up", attached="0", draft=False, layout="shell"):
        self.calls, self.events, self.restart, self.attached, self.draft = [], [], restart, attached, draft
        self.layout, self.gone_panes, self.new_name = layout, set(), None
        self.panes = {"%9": ["work", "$3", 500, 4242], "%10": ["other", "$4", 501, 4343]}
        self.alive = {4242: True, 4343: True}
        self.sessions = {"$3": True, "$4": True}
        self.new_cmd, self.typed = None, False

    def tmux(self, *a):
        self.calls.append(a)
        op = a[0]
        if op == "send-keys" and "-l" in a:
            self.typed = True
        if op == "send-keys" and a[-1] == "Enter":
            self.alive[self.panes[a[2]][3]] = False
            self.events.append("exit")
            if self.layout == "direct":
                self.sessions[self.panes[a[2]][1]] = False
        if op == "kill-pane":
            self.gone_panes.add(a[2])
            self.events.append("kill-pane")
        if op == "kill-session":
            self.sessions[a[2]] = False
            self.events.append("kill")
        if op == "new-session":
            self.new_cmd, self.new_name = a[-1], a[a.index("-s") + 1]
            self.events.append("new-session")
            if self.restart == "refused":
                return 1, ""
            self.alive[700] = self.restart in ("up", "flash")
            self.sessions["$new"] = True
            return 0, ""
        if op == "display" and a[-1] == "#{session_attached}":
            return 0, self.attached + "\n"
        if op == "list-panes":
            return (0, "700\n") if self.sessions.get("$new") else (1, "")
        if op == "has-session":
            names = {p[0] for p in self.panes.values() if self.sessions.get(p[1])}
            names |= {self.new_name} if self.sessions.get("$new") else set()
            return (0, "") if (a[2][1:] in names if a[2].startswith("=") else self.sessions.get(a[2])) else (1, "")
        return 0, ""

    def pane_state(self, pane):
        p = self.panes.get(pane)
        if not p or not self.sessions.get(p[1]) or pane in self.gone_panes:
            return None
        screen = "❯ half written" if self.draft else "❯\xa0"
        return {"session": p[0], "session_id": p[1], "pane_pid": p[2], "cx": 14 if self.draft else 2, "cy": 0,
                "alone": not (self.layout == "shared" and not self.alive[p[3]]), "screen": screen}

    def cursor_line(self, state):
        return "❯ /exit" if self.typed and not self.draft else state["screen"].replace("\xa0", " ").rstrip()

    def ps_table(self):
        t = {1: (0, "x", "launchd"), 500: (1, "x", "-zsh"), 501: (1, "x", "-zsh")}
        for pane, (_, sess, shell, pid) in self.panes.items():
            if self.alive[pid]:
                t[pid] = (shell, "t0", "claude --dangerously-skip-permissions")
        if self.alive.get(700):
            t[700] = (1, "t1", "/usr/local/bin/claude --dangerously-skip-permissions")
            self.alive[700] = self.restart != "flash"  # flash: up for one look, gone at the next (a resume that fails)
        return t

    def patches(self):
        return [mock.patch.object(reaper, "tmux", side_effect=self.tmux),
                mock.patch.object(reaper, "pane_state", side_effect=self.pane_state),
                mock.patch.object(reaper, "cursor_line", side_effect=self.cursor_line),
                mock.patch.object(reaper, "ps_table", side_effect=self.ps_table),
                mock.patch.object(reaper, "pane_exists", side_effect=lambda p: bool(self.pane_state(p))),
                mock.patch.object(reaper, "foreground", return_value=True),
                mock.patch.object(reaper, "claude_bin", return_value="/usr/local/bin/claude"),
                mock.patch.object(reaper.time, "sleep")]

    def __enter__(self):
        from contextlib import ExitStack
        self.stack = ExitStack()
        for p in self.patches():
            self.stack.enter_context(p)
        return self

    def __exit__(self, *exc):
        self.stack.close()


class Candidates(Fixture):
    def found(self, seen, mb=3000.0, host=None, argv=PLAIN, **cfg):
        with (host or Host()):
            return reaper.mem_recycle_candidates(seen, dict(self.cfg, **cfg), lambda pid: mb, lambda pid: argv,
                                                 self.settings)

    def test_a_big_idle_session_kept_by_soft_reasons_only_is_a_candidate(self):
        self.assertEqual([(mb, s["tmux"]) for mb, s in self.found(self.seen(self.session()))], [(3000.0, "work")])

    def test_below_the_footprint_floor_or_the_idle_time_it_is_not(self):
        self.assertEqual(self.found(self.seen(self.session()), mb=1900.0), [])
        self.assertEqual(self.found(self.seen(self.session(idle_min=10))), [])

    def test_the_boundaries_themselves_are_candidates(self):
        self.assertEqual(len(self.found(self.seen(self.session(idle_min=30.0)), mb=2048.0)), 1)
        self.assertEqual(self.found(self.seen(self.session(idle_min=29.99)), mb=2048.0), [])
        self.assertEqual(self.found(self.seen(self.session(idle_min=30.0)), mb=2047.9), [])

    def test_the_keys_move_the_floors(self):
        s = self.seen(self.session(idle_min=20))
        self.assertEqual(self.found(s, mb=1000.0), [])
        self.assertEqual(len(self.found(s, mb=1000.0, MEM_RECYCLE_IDLE_MINUTES="15", MEM_RECYCLE_MIN_MB="900")), 1)

    def test_every_reason_that_does_not_block_leaves_the_candidacy(self):
        soft = ["idle:45<60min", "claim-unknown(no-worktree)", "issue-unknown:#1", "issue-open:#2", "check-by-open",
                "check-by-unknown", "open-pr:o/r#3", "open-pr-unknown:b", "named-claim:#4", "owed-step:#5",
                "uncommitted:wt", "unpushed:wt", "handoff-missing:x.md"]
        self.assertEqual(len(self.found(self.seen(self.session(), keep=soft))), 1)
        for k in soft:
            with self.subTest(k):
                self.assertEqual(len(self.found(self.seen(self.session(), keep=[k]))), 1)

    def test_each_blocking_reason_alone_removes_the_candidacy(self):
        blocking = ["protected", "never-close:uiux-a", "never-kill:70987", "vim-mode", "not-foreground",
                    "subagent-active", "shell-child", "loop-pending", "scheduled-task", "transcript-unread",
                    "child-process", "waiting", "waiting-keyword", "handoff-pending:prompt", "status:busy", "kind:bg",
                    "routed:#5", "card-open:#3", "card-unknown:#3", "held-unknown:#4", "unchecked:wt", "alarm-passed",
                    "never-close", "stalled:#9", "judge-timeout", "unjudged:run-budget", "state-error"]
        for k in blocking:
            with self.subTest(k):
                self.assertEqual(self.found(self.seen(self.session(), keep=[*SOFT, k])), [])

    def test_an_unknown_new_keep_reason_blocks_by_default(self):
        self.assertEqual(self.found(self.seen(self.session(), keep=[*SOFT, "some-reason-added-next-year"])), [])

    def test_a_session_nothing_keeps_is_the_idle_closes_not_a_candidate(self):
        self.assertEqual(self.found(self.seen(self.session(), keep=[])), [])

    def test_a_protected_or_never_close_name_is_never_a_candidate_even_at_10000_mb(self):
        for name in ("keep-me", "uiux-1", "homepage-x", "anyfast-a", "infra", "relay-sop-3"):
            with self.subTest(name):
                host = Host()
                host.panes["%9"][0] = name  # the pane really is that session: only the name keeps it out
                self.assertEqual(self.found(self.seen(self.session(tmux=name, name=name)), mb=10000.0, host=host), [])
        host = Host()
        host.panes["%9"][0] = "plain"  # the control: the same fake host, a name nothing holds
        self.assertEqual(len(self.found(self.seen(self.session(tmux="plain", name="plain")), host=host)), 1)

    def test_a_background_unattached_busy_or_errored_row_is_not_a_candidate(self):
        for kw in ({"kind": "bg"}, {"unattached": True}, {"status": "busy"}, {"pane": ""}):
            with self.subTest(kw):
                self.assertEqual(self.found(self.seen(self.session(**kw))), [])
        self.assertEqual(self.found([(self.session(), SOFT, "error")]), [])

    def test_a_draft_in_the_prompt_an_attached_client_or_an_unreadable_one_is_not(self):
        self.assertEqual(self.found(self.seen(self.session()), host=Host(draft=True)), [])
        self.assertEqual(self.found(self.seen(self.session()), host=Host(attached="1")), [])
        self.assertEqual(self.found(self.seen(self.session()), host=Host(attached="")), [])

    def test_a_session_sharing_its_tmux_session_or_whose_pane_changed_is_not(self):
        host = Host()
        host.pane_state = lambda pane: dict(Host.pane_state(host, pane), alone=False)
        self.assertEqual(self.found(self.seen(self.session()), host=host), [])
        host.pane_state = lambda pane: dict(Host.pane_state(host, pane), session="someone-else")
        self.assertEqual(self.found(self.seen(self.session()), host=host), [])

    def test_an_unreadable_footprint_is_no_candidate_and_is_read_only_after_the_cheap_filters(self):
        asked = []
        footprint = lambda pid: asked.append(pid)  # noqa: E731
        seen = self.seen(self.session(), self.session(tmux="b", pane="%10", pid=4343, idle_min=3))
        with Host():
            argv_asked = []
            reader = lambda pid: argv_asked.append(pid) or PLAIN  # noqa: E731
            self.assertEqual(reaper.mem_recycle_candidates(seen, self.cfg, footprint, reader), [])
            self.assertEqual(reaper.mem_recycle_candidates(seen, self.cfg, lambda pid: 1000.0, reader), [])
        self.assertEqual(asked, [4242])  # the session idle 3 min never reached the reader
        self.assertEqual(argv_asked, [])  # the argv is read for a real candidate only: past the footprint floor

    def test_largest_footprint_first(self):
        seen = self.seen(self.session(), self.session(tmux="other", name="other", sid=SID2, pane="%10", pid=4343))
        sizes = {4242: 2500.0, 4343: 3500.0}
        with Host():
            got = reaper.mem_recycle_candidates(seen, self.cfg, lambda pid: sizes[pid])
        self.assertEqual([s["tmux"] for _, s in got], ["other", "work"])


class Footprint(unittest.TestCase):
    def read(self, rc, out, pid=81576):
        calls = []

        def runner(cmd, timeout=30):
            calls.append(cmd)
            return rc, out
        return reaper.footprint_mb(pid, runner), calls

    def test_the_output_this_host_prints_is_read_in_mb_with_compressed_pages_in_it(self):
        mb, calls = self.read(0, SAMPLE)
        self.assertAlmostEqual(mb, 2988052488 / (1 << 20))
        self.assertEqual(calls[0][0], "/usr/bin/footprint")
        self.assertEqual(calls[0][-2:], ["-p", "81576"])

    def test_the_unit_forms_footprint_can_print(self):
        for text, want in (("Footprint: 3009 MB (16384", 3009.0), ("Footprint: 2 GB (16384", 2048.0),
                           ("Footprint: 512 KB (16384", 0.5), ("Footprint: 1048576 B (16384", 1.0)):
            with self.subTest(text):
                self.assertAlmostEqual(self.read(0, f"claude [81576]: 64-bit    {text} bytes per page)\n")[0], want)

    def test_garbage_a_failed_run_another_pid_or_zero_is_none(self):
        self.assertIsNone(self.read(0, "")[0])
        self.assertIsNone(self.read(0, "no footprint here\n")[0])
        self.assertIsNone(self.read(66, SAMPLE)[0])
        self.assertIsNone(self.read(0, SAMPLE, pid=1)[0])
        self.assertIsNone(self.read(0, "claude [81576]: 64-bit    Footprint: 0 B (16384 bytes per page)\n")[0])
        self.assertIsNone(self.read(0, "claude [81576]: 64-bit    Footprint: abc MB\n")[0])


class LaunchFlags(unittest.TestCase):
    def test_flags_and_their_values_stay_and_resume_continue_and_session_id_go(self):
        argv = ["claude", "--dangerously-skip-permissions", "--name", "a b", "--resume", "OLD", "--model", "opus",
                "-c", "--session-id", "X", "--effort=high", "--add-dir", "/a", "/b", "-r", "--fork-session",
                "a prompt that is not sent again"]
        self.assertEqual(reaper.launch_args(argv), ["--name", "a b", "--model", "opus", "--effort=high", "--add-dir",
                                                    "/a", "/b"])
        self.assertEqual(reaper.launch_args(["claude", "--resume=OLD", "--continue", "--", "x"]), [])
        self.assertEqual(reaper.launch_args(["claude"]), [])

    def test_a_permission_flag_is_never_carried_whatever_the_old_argv_holds(self):
        cases = [["--dangerously-skip-permissions"], ["--allow-dangerously-skip-permissions"],
                 ["--permission-mode", "plan"], ["--permission-mode=acceptEdits"], ["--permission-mode", "bypassPermissions"],
                 ["--dangerously-skip-permissions", "--permission-mode", "plan", "--allow-dangerously-skip-permissions"],
                 ["--permission-mode"]]
        for flags in cases:
            for pos in (0, 1):
                with self.subTest(flags=flags, pos=pos):
                    mid = ["--model", "opus"]
                    argv = ["claude", *(flags + mid if pos else mid + flags), "--name", "x"]
                    kept = reaper.launch_args(argv)
                    self.assertEqual(kept, ["--model", "opus", "--name", "x"])
                    self.assertFalse([k for k in kept if "permission" in k or k in ("plan", "acceptEdits")])

    def test_the_mode_an_argv_asks_for(self):
        mode = reaper.argv_permission_mode
        self.assertEqual(mode(["claude", "--name", "x"]), "")
        self.assertEqual(mode(["claude", "--dangerously-skip-permissions"]), "bypassPermissions")
        self.assertEqual(mode(["claude", "--allow-dangerously-skip-permissions"]), "bypassPermissions")
        self.assertEqual(mode(["claude", "--permission-mode", "plan"]), "plan")
        self.assertEqual(mode(["claude", "--permission-mode=acceptEdits"]), "acceptEdits")
        self.assertEqual(mode(["claude", "--dangerously-skip-permissions", "--permission-mode", "bypassPermissions"]),
                         "bypassPermissions")
        self.assertIsNone(mode(["claude", "--dangerously-skip-permissions", "--permission-mode", "plan"]))  # disagree


class SettingsDefault(Fixture):
    def test_only_the_default_mode_is_read(self):
        self.default_mode("plan")
        self.assertEqual(reaper.settings_default_mode(self.settings), "plan")

    def test_unreadable_missing_or_odd_is_no_default(self):
        self.assertEqual(reaper.settings_default_mode(self.settings), "")
        self.settings.write_text("{not json")
        self.assertEqual(reaper.settings_default_mode(self.settings), "")
        for doc in ({}, {"permissions": None}, {"permissions": []}, {"permissions": {"defaultMode": 3}}, [1]):
            self.settings.write_text(json.dumps(doc))
            self.assertEqual(reaper.settings_default_mode(self.settings), "", doc)


class Round(Fixture):
    def two(self):
        return self.seen(self.session(), self.session(tmux="other", name="other", sid=SID2, pane="%10", pid=4343))

    def run_round(self, host, seen, mode="apply", apply=True, live=True, sizes=None, argv=PLAIN, **cfg):
        sizes = sizes or {4242: 2500.0, 4343: 3500.0}
        events = host.events
        real_record = reaper.write_record

        def record(*a, **k):
            events.append("record")
            return real_record(*a, **k)
        extra = [mock.patch.object(reaper, "write_record", side_effect=record),
                 mock.patch.object(reaper, "finish_close"), mock.patch.object(reaper, "comment"),
                 mock.patch.object(reaper, "verify", return_value=[])]
        with host:
            from contextlib import ExitStack
            with ExitStack() as es:
                started = [es.enter_context(m) for m in extra]
                out = reaper.mem_recycle_round(dict(self.cfg, MEM_RECYCLE=mode, **cfg), NOW, seen, [], apply, live,
                                               lambda pid: sizes[pid], lambda pid: argv, self.settings)
            self.finish_close, self.comment = started[1], started[2]
        return out

    def test_shadow_reports_the_candidates_and_changes_nothing(self):
        host = Host()
        found, acted, notes, alerts = self.run_round(host, self.two(), mode="shadow")
        self.assertEqual((len(found), acted, alerts), (2, 0, []))
        self.assertIn("mem recycle: candidate other 33333333 3500 MB idle 45 min", notes)
        self.assertIn("mem recycle: candidate work 11111111 2500 MB idle 45 min", notes)
        changing = [c for c in host.calls if c[0] in ("send-keys", "kill-session", "kill-pane", "new-session")]
        self.assertEqual(changing, [])
        self.assertEqual(host.events, [])
        self.assertFalse((self.d / "reaped").exists())

    def test_a_run_that_does_not_apply_reports_only_whatever_the_mode(self):
        for kw in ({"apply": False}, {"live": False}):
            with self.subTest(kw):
                host = Host()
                found, acted, notes, _ = self.run_round(host, self.two(), **kw)
                self.assertEqual((len(found), acted, host.events), (2, 0, []))

    def test_off_reads_nothing(self):
        host = Host()
        self.assertEqual(self.run_round(host, self.two(), mode="off"), ([], 0, [], []))
        self.assertEqual(host.calls, [])

    def test_the_path_row_has_mode_candidates_and_acted(self):
        live = dict(self.cfg, MEM_RECYCLE="shadow")
        found = [(3000.0, {}), (2500.0, {})]
        row = lambda cfg, apply, acted=0: reaper.path_rows(cfg, apply, [], [], 0, [], 0, mem=found, mem_acted=acted)["MEM_RECYCLE"]  # noqa: E731
        self.assertEqual(row(live, True), ("shadow", 2, 0))
        self.assertEqual(row(dict(live, MEM_RECYCLE="apply"), True, 1), ("apply", 2, 1))
        self.assertEqual(row(dict(live, MEM_RECYCLE="apply"), False), ("apply (report-only run)", 2, 0))
        self.assertEqual(reaper.path_rows(live, True, [], [], 0, [], 0)["MEM_RECYCLE"], ("shadow", 0, 0))
        self.assertIn("- MEM_RECYCLE: shadow; candidates 2; acted 0 (reports only, closes nothing)",
                      reaper.path_lines({"MEM_RECYCLE": row(live, True)}))
        self.assertEqual(reaper.DEFAULTS["MEM_RECYCLE"], "shadow")
        self.assertEqual([reaper.DEFAULTS[k] for k in ("MEM_RECYCLE_MIN_MB", "MEM_RECYCLE_IDLE_MINUTES", "MEM_RECYCLE_MAX")],
                         ["2048", "30", "1"])

    def test_apply_recycles_one_of_two_the_larger_in_the_order_record_close_restart(self):
        host = Host()
        self.default_mode("bypassPermissions")  # the person's own default: a plain resume gives the same mode
        argv = ["claude", "--dangerously-skip-permissions", "--name", "other", "--resume", "OLD-ID", "--model", "opus",
                "--append-system-prompt", "SECRET-ARGV-VALUE"]
        found, acted, notes, alerts = self.run_round(host, self.two(), argv=argv)
        self.assertEqual((len(found), acted), (2, 1))
        self.assertEqual(host.events, ["record", "exit", "kill", "new-session"])
        sent = [c for c in host.calls if c[0] in ("send-keys", "kill-session", "kill-pane", "new-session")]
        self.assertTrue(all(c[2] in ("%10", "$4", "other") or c[0] == "new-session" for c in sent), sent)
        self.assertFalse([c for c in host.calls if "%9" in c and c[0] != "display"], "the smaller session was touched")
        new = [c for c in host.calls if c[0] == "new-session"][0]
        self.assertEqual(new[:6], ("new-session", "-d", "-s", "other", "-c", "/w"))
        self.assertEqual(new[-1], "/usr/local/bin/claude --name other --model opus "
                                  f"--append-system-prompt SECRET-ARGV-VALUE --resume {SID2}")
        self.assertNotIn("OLD-ID", new[-1])
        self.assertNotIn("permission", new[-1])
        self.assertIn("mem recycle: recycled other (33333333) at 3500 MB, restarted with claude --resume", notes)
        self.assertEqual(alerts, [])
        rec = json.loads((self.d / "reaped" / "other.json").read_text())
        self.assertEqual((rec["status"], rec["recycle"]["outcome"], rec["recycle"]["before_mb"], rec["claims"]),
                         ("reaped", "restarted", 3500, ["o/r#7"]))
        self.assertEqual(rec["close"]["reason"], "mem-recycle")
        self.assertEqual(json.loads((self.d / "state" / "mem-recycle.json").read_text())[SID2]["mb"], 3500)
        # a recycle is not a close of the claim: no comment, no closed-sessions entry
        self.finish_close.assert_not_called()
        self.comment.assert_not_called()
        self.assertFalse((self.d / "closed.md").exists())

    def test_the_argv_never_reaches_the_report_the_record_the_state_or_an_alert(self):
        host = Host()
        argv = ["claude", "--append-system-prompt", "SECRET-ARGV-VALUE"]
        _, _, notes, alerts = self.run_round(host, self.two(), argv=argv)
        text = "\n".join([*notes, *alerts] + [p.read_text() for p in self.d.rglob("*") if p.is_file()])
        self.assertNotIn("SECRET-ARGV-VALUE", text)
        host = Host(restart="dies")
        _, _, notes, alerts = self.run_round(host, self.two(), argv=argv)
        self.assertNotIn("SECRET-ARGV-VALUE", "\n".join([*notes, *alerts]))

    BLOCKED = "a plain resume would change its permission mode; the default mode in settings is a person's step"

    def listed(self, notes, who="other 33333333 3500 MB idle 45 min"):
        return [n for n in notes if n.startswith(f"mem recycle: candidate {who}")]

    def test_the_permission_mode_rows_in_every_mode_of_the_key(self):
        bypass, plan = ["claude", "--dangerously-skip-permissions", "--name", "o"], ["claude", "--permission-mode", "plan"]
        rows = [  # argv, the settings default ("" none), recycled
            ("no mode, no default", PLAIN, "", True), ("no mode, a default", PLAIN, "plan", True),
            ("bypass flag, same default", bypass, "bypassPermissions", True),
            ("allow flag, same default", ["claude", "--allow-dangerously-skip-permissions"], "bypassPermissions", True),
            ("mode flag, same default", plan, "plan", True),
            ("mode=value, same default", ["claude", "--permission-mode=plan"], "plan", True),
            ("bypass flag, no default", bypass, "", False), ("bypass flag, another default", bypass, "plan", False),
            ("mode flag, another default", plan, "acceptEdits", False),
            ("flags that disagree", ["claude", "--dangerously-skip-permissions", "--permission-mode", "plan"], "plan", False)]
        for label, argv, default, recycled in rows:
            for mode in ("shadow", "apply"):
                with self.subTest(label, mode=mode):
                    shutil.rmtree(self.d / "reaped", ignore_errors=True)
                    self.settings.unlink(missing_ok=True)
                    if default:
                        self.default_mode(default)
                    host = Host()
                    found, acted, notes, alerts = self.run_round(host, self.two(), mode=mode, argv=argv)
                    self.assertEqual(len(found), 2)  # listed either way
                    line = self.listed(notes)
                    self.assertEqual(len(line), 1)
                    self.assertEqual(line[0].endswith(f"(not recycled: {self.BLOCKED})"), not recycled, line)
                    self.assertEqual(acted, 1 if recycled and mode == "apply" else 0)
                    news = [c for c in host.calls if c[0] == "new-session"]
                    self.assertEqual(len(news), 1 if recycled and mode == "apply" else 0)
                    for n in news:
                        self.assertNotIn("permission", n[-1])

    def test_an_argv_that_cannot_be_read_is_listed_never_recycled_and_nothing_is_closed(self):
        for mode in ("shadow", "apply"):
            with self.subTest(mode):
                host = Host()
                found, acted, notes, alerts = self.run_round(host, self.two(), mode=mode, argv=None)
                self.assertEqual((len(found), acted, alerts), (2, 0, []))
                self.assertEqual(self.listed(notes), ["mem recycle: candidate other 33333333 3500 MB idle 45 min "
                                                      "(not recycled: launch flags unreadable)"])
                self.assertEqual([c for c in host.calls if c[0] in ("send-keys", "kill-session", "new-session")], [])
                self.assertFalse(any("plain claude --resume" in n for n in notes))

    def test_a_larger_candidate_that_cannot_be_recycled_does_not_use_the_rounds_one_recycle(self):
        host = Host()
        argvs = {4242: PLAIN, 4343: ["claude", "--dangerously-skip-permissions"]}  # the larger asks for bypass, no default
        seen = self.two()
        sizes = {4242: 2500.0, 4343: 3500.0}
        with host:
            found, acted, notes, alerts = reaper.mem_recycle_round(
                self.cfg, NOW, seen, [], True, True, lambda pid: sizes[pid], lambda pid: argvs[pid], self.settings)
        self.assertEqual([(s["tmux"], bool(s["mem_blocked"])) for _, s in found], [("other", True), ("work", False)])
        self.assertEqual(acted, 1)
        self.assertTrue(any(n.startswith("mem recycle: recycled work (11111111)") for n in notes), notes)
        self.assertFalse([c for c in host.calls if c[0] in ("send-keys", "kill-session", "new-session") and "%10" in c])
        self.assertEqual(reaper.path_rows(self.cfg, True, [], [], 0, [], 0, mem=found, mem_acted=acted)["MEM_RECYCLE"],
                         ("apply", 2, 1))
        # only the blocked one: a candidate, acted 0
        with Host():
            found, acted, _, _ = reaper.mem_recycle_round(self.cfg, NOW, seen[1:], [], True, True,
                                                          lambda pid: sizes[pid], lambda pid: argvs[4343], self.settings)
        self.assertEqual(reaper.path_rows(self.cfg, True, [], [], 0, [], 0, mem=found, mem_acted=acted)["MEM_RECYCLE"],
                         ("apply", 1, 0))

    def test_a_standing_candidate_a_person_holds_is_not_a_zero_reap_alert(self):
        rows = {"IDLE": ("apply", 0, 0), "MEM_RECYCLE": ("apply", 1, 0)}
        for at in (NOW, NOW + 1800, NOW + 3600):
            lines, due = reaper.round_alerts(self.cfg, rows, [], self.d / "alerts", at, True)
        self.assertEqual((lines, due), ([], []))
        rows = {"IDLE": ("apply", 1, 0)}  # the check still works for a path that should have acted
        for at in (NOW + 7200, NOW + 9000):
            lines, due = reaper.round_alerts(self.cfg, rows, [], self.d / "alerts", at, True)
        self.assertEqual(len(due), 1)

    def test_a_session_that_is_not_alone_at_kill_time_is_closed_not_restarted_and_that_is_an_alert(self):
        host = Host(layout="shared")
        found, acted, notes, alerts = self.run_round(host, self.two())
        self.assertEqual(acted, 1)
        self.assertEqual(host.events, ["record", "exit", "kill-pane"])
        self.assertEqual([c for c in host.calls if c[0] in ("new-session", "kill-session")], [])
        self.assertIn("mem recycle: closed other (33333333) at 3500 MB, not restarted", notes)
        self.assertEqual(len(alerts), 1)
        self.assertIn("other (33333333) was closed at 3500 MB and not restarted: its tmux session is still there", alerts[0])
        self.assertIn(f"claude --resume {SID2}", alerts[0])
        rec = json.loads((self.d / "reaped" / "other.json").read_text())
        self.assertEqual((rec["status"], rec["recycle"]["outcome"]), ("reaped", "not-restarted"))
        self.assertFalse((self.d / "state" / "mem-recycle.json").exists())

    def test_a_claude_that_is_the_panes_own_process_takes_its_session_with_it_and_is_restarted(self):
        host = Host(layout="direct")  # killed_session is False here: reap found no pane left to kill
        found, acted, notes, alerts = self.run_round(host, self.two())
        self.assertEqual((acted, alerts), (1, []))
        self.assertEqual(host.events, ["record", "exit", "new-session"])
        self.assertTrue(any(n.startswith("mem recycle: recycled other (33333333)") for n in notes), notes)

    def test_the_cap_is_a_key(self):
        host = Host()
        _, acted, _, _ = self.run_round(host, self.two(), MEM_RECYCLE_MAX="2")
        # the fake host knows one restart: the second close is attempted, the cap is what stops a third
        self.assertEqual(acted, 2)
        self.assertEqual(len([c for c in host.calls if c[0] == "new-session"]), 2)

    def test_a_restart_that_does_not_come_up_is_an_alert_the_record_says_so_and_nothing_retries(self):
        for restart in ("dies", "refused", "flash"):
            with self.subTest(restart):
                shutil.rmtree(self.d / "reaped", ignore_errors=True)
                host = Host(restart=restart)
                _, acted, notes, alerts = self.run_round(host, self.two())
                self.assertEqual(acted, 1)
                self.assertEqual(len(alerts), 1)
                self.assertIn(f"other (33333333) was closed at 3500 MB and its restart is not confirmed (not retried)",
                              alerts[0])
                self.assertIn(f"claude --resume {SID2}", alerts[0])
                rec = json.loads((self.d / "reaped" / "other.json").read_text())
                self.assertEqual((rec["status"], rec["recycle"]["outcome"]), ("reaped", "restart-unconfirmed"))
                self.assertEqual(len([c for c in host.calls if c[0] == "new-session"]), 1)
                self.assertFalse((self.d / "state" / "mem-recycle.json").exists())  # no "recycled" line will follow

    def test_a_skipped_close_is_not_a_recycle_and_does_not_use_the_cap(self):
        host = Host()
        seen = self.two()
        with open(seen[1][0]["file"], "w") as fh:  # the larger session was prompted since gather
            json.dump({"status": "busy", "statusUpdatedAt": 2}, fh)
        found, acted, notes, _ = self.run_round(host, seen)
        self.assertEqual(acted, 1)
        self.assertTrue(any(n.startswith("mem recycle: kept other (33333333) (skipped:session-changed)") for n in notes))
        self.assertTrue(any(n.startswith("mem recycle: recycled work") for n in notes))

    def test_the_next_round_reports_before_and_after_once(self):
        host = Host()
        self.run_round(host, self.two())
        again = [{"sid": SID2, "pid": 700, "start": "t1"}, {"sid": SID, "pid": 4242, "start": "t0"}]
        sizes = {700: 410.0}
        got = reaper.mem_recycled_notes(self.cfg, again, NOW + 1800, True, lambda pid: sizes[pid])
        self.assertEqual(got, ["recycled other: 3500 -> 410 MB"])
        self.assertEqual(reaper.mem_recycled_notes(self.cfg, again, NOW + 3600, True, lambda pid: sizes[pid]), [])

    def test_the_same_pid_is_not_a_recycle_and_a_preview_keeps_the_entry(self):
        self.run_round(Host(), self.two())
        same = [{"sid": SID2, "pid": 4343, "start": "t0"}]
        self.assertEqual(reaper.mem_recycled_notes(self.cfg, same, NOW + 1800, True, lambda pid: 1.0), [])
        new = [{"sid": SID2, "pid": 700, "start": "t1"}]
        self.assertEqual(len(reaper.mem_recycled_notes(self.cfg, new, NOW + 1800, False, lambda pid: 410.0)), 1)
        self.assertEqual(len(reaper.mem_recycled_notes(self.cfg, new, NOW + 1800, True, lambda pid: 410.0)), 1)
        self.assertEqual(reaper.mem_recycled_notes(self.cfg, new, NOW + 1800, True, lambda pid: 410.0), [])


class Main(Fixture):
    """main() on a live config in a scratch HOME: the candidate line, the Close paths row and the recycle itself."""

    def run_main(self, mode, apply=1, restart="up"):
        host = Host(restart=restart)
        conf = self.d / "session-reaper.conf"
        conf.write_text(f"REPORT={self.d / 'report.md'}\nCC_NEVER_KILL_PIDS=\nREAPED_DIR={self.d / 'reaped'}\n"
                        f"CLOSED_LOG={self.d / 'closed.md'}\nSTATE_DIR={self.d / 'state'}\nDEAD_CLAIMS=off\nBARE_TMUX=off\n"
                        f"BG_STOP=off\nNEVER_CLOSE=\nPROTECT=\nSESSION_STATE=off\nDISPATCH_FILE=\nAPPLY={apply}\n"
                        f"MEM_RECYCLE={mode}\n")
        s = self.session(tmux="other", name="other", sid=SID2, pane="%10", pid=4343, descendants=0)
        with host:
            from contextlib import ExitStack
            with ExitStack() as es:
                for m in [mock.patch.object(reaper, "CONFIG", conf), mock.patch.object(reaper, "gather", return_value=[s]),
                          mock.patch.object(reaper, "prefetch"), mock.patch.object(reaper, "recover_exiting", return_value=[]),
                          mock.patch.object(reaper, "decide", return_value=list(SOFT)),
                          mock.patch.object(reaper, "confirm_close", side_effect=lambda s, cfg, keep: keep),
                          mock.patch.object(reaper, "proc_argv", return_value=PLAIN),
                          mock.patch.object(reaper, "footprint_mb", return_value=3500.0),
                          mock.patch.object(reaper, "verify", return_value=[]), mock.patch.object(reaper, "write_done_markers", return_value=[])]:
                    es.enter_context(m)
                self.alert = es.enter_context(mock.patch.object(reaper, "alert"))
                rc = reaper.main(["--config", str(conf)])
        return rc, (self.d / "report.md").read_text(), host

    def test_shadow_lists_the_candidate_and_the_row_and_changes_nothing(self):
        rc, report, host = self.run_main("shadow")
        self.assertEqual(rc, 0)
        self.assertIn("- mem recycle: candidate other 33333333 3500 MB idle 45 min", report)
        self.assertIn("- MEM_RECYCLE: shadow; candidates 1; acted 0 (reports only, closes nothing)", report)
        self.assertEqual([c for c in host.calls if c[0] in ("send-keys", "kill-session", "new-session")], [])

    def test_apply_recycles_the_candidate_and_the_row_says_so(self):
        rc, report, host = self.run_main("apply")
        self.assertEqual(rc, 0)
        self.assertEqual(host.events, ["exit", "kill", "new-session"])
        self.assertEqual(json.loads((self.d / "reaped" / "other.json").read_text())["recycle"]["outcome"], "restarted")
        self.alert.assert_not_called()
        self.assertIn("- MEM_RECYCLE: apply; candidates 1; acted 1", report)
        self.assertIn("recycled other (33333333) at 3500 MB", report)

    def test_an_unconfirmed_restart_is_an_alert_in_the_report_and_is_sent_to_the_channel(self):
        rc, report, host = self.run_main("apply", restart="dies")
        self.assertIn("restart is not confirmed (not retried)", report.split("## Alerts")[1].split("##")[0])
        self.assertIn("- MEM_RECYCLE: apply; candidates 1; acted 1", report)
        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[2], "session-reaper: memory recycle:")
        self.assertEqual(len(self.alert.call_args.args[1]), 1)
        self.assertIn("restart is not confirmed", self.alert.call_args.args[1][0])
        self.assertEqual(len([c for c in host.calls if c[0] == "new-session"]), 1)

    def test_a_run_that_does_not_apply_reports_the_row_as_report_only(self):
        rc, report, host = self.run_main("apply", apply=0)
        self.assertIn("- MEM_RECYCLE: apply (report-only run); candidates 1; acted 0 (reports only, closes nothing)", report)
        self.assertEqual([c for c in host.calls if c[0] in ("send-keys", "kill-session", "new-session")], [])


class Promotion(unittest.TestCase):
    def test_only_a_pull_request_promotes_it(self):
        self.assertIn("MEM_RECYCLE", reaper.PR_ONLY_SOURCES)
        self.assertNotIn("MEM_RECYCLE", reaper.SHADOW_SOURCES)  # no clean-round streak counts it, so none flips it

    def test_a_clean_streak_never_writes_apply_to_the_policy(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        conf = d / "session-reaper.conf"
        conf.write_text("APPLY=1\nMEM_RECYCLE=shadow\n")
        cfg = dict(reaper.DEFAULTS, MEM_RECYCLE="shadow", STATE_DIR=str(d / "state"))
        with mock.patch.object(reaper, "CONFIG", conf):
            for i in range(12):
                reaper.shadow_rounds(cfg, str(conf), [], d / "state", NOW + i * 3600)
        self.assertEqual(conf.read_text(), "APPLY=1\nMEM_RECYCLE=shadow\n")


if __name__ == "__main__":
    unittest.main()
