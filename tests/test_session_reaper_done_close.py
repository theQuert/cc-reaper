#!/usr/bin/env python3
"""stima-api#11279: finished sessions and their tmux were not closed.

Each class is one root cause; every test here fails on the reaper before #11279:
- SystemInputs: rc-reconnect's /rename and /remote-control moved the idle clock and voided SESSION-DONE.
- RecoverBareShell: an `exiting` record whose issue comment never confirms left its bare shell open (machb-10692, 97 h).
- ShadowCounters: DONE_GRACE, BARE_TMUX and BG_STOP had no clean-round counter, so they could never be promoted.
- OracleDeadline: a slow oracle made the round time out; now a deadline keeps the rest and the round reports.
- Alerts: alive-after-done and zero-reap streaks, and a shadow path never reads as acting (#11284).
- BackgroundStop: the `loop #N` background sessions, judged from the daemon roster and the job state only.
- CardReadBack (review of 31112c1): a claim on another repo's number, a pull request, a card unreadable for hours,
  and a failed comment read asked again by every decide trial.
Run: python3 -I -B tests/test_session_reaper_done_close.py
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reaper = load("session_reaper_done_close", ROOT / "shell" / "session-reaper.py")
ss = load("session_state_done_close", ROOT / "shell" / "session_state.py")
reaper.held_checkbys = lambda *a: []  # no GitHub search here
reaper.ROSTER = Path("/nonexistent/cc-reaper-test/roster.json")  # never the live daemon roster
REAL_ISSUE_COMMENTS = reaper.issue_comments  # CardReadBack tests the reader itself
reaper.issue_comments = lambda repo, num, cfg=None: []  # no GitHub read here
CFG = dict(reaper.DEFAULTS, PROTECT="keep-* ci", IDLE_MINUTES="60", DISPATCH_FILE="",
           CLOSED_LOG=os.path.join(tempfile.gettempdir(), "cc-reaper-test-closed-sessions.md"))  # never the real log
NOW = 1_800_000_000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


# The records rc-reconnect leaves, copied from a real transcript (Claude Code 2.1.323, session 7d0b5a89, lines
# 10373-10381); only uuids, cwd and the timestamps are dropped or moved.
def rename_records(t, name="credit-alerts"):
    return [
        {"type": "system", "subtype": "local_command", "level": "info", "timestamp": iso(t),
         "content": "<command-name>/remote-control</command-name>\n            <command-message>remote-control"
                    "</command-message>\n            <command-args></command-args>"},
        {"type": "system", "subtype": "local_command", "level": "info", "timestamp": iso(t),
         "content": "<local-command-stdout>Remote Control active</local-command-stdout>",
         "commandRun": {"command": "remote-control", "args": ""}},
        {"type": "system", "subtype": "bridge_status", "timestamp": iso(t + 1),
         "content": "/remote-control is active · Continue here, or on claude.ai/code"},
        {"type": "system", "subtype": "local_command", "level": "info", "timestamp": iso(t + 1),
         "content": f"<command-name>/rename</command-name>\n            <command-message>rename</command-message>\n"
                    f"            <command-args>{name}</command-args>"},
        {"type": "system", "subtype": "local_command", "level": "info", "timestamp": iso(t + 1),
         "content": f"<local-command-stdout>Session renamed to: {name}</local-command-stdout>",
         "commandRun": {"command": "rename", "args": name}},
        {"type": "user", "isMeta": True, "timestamp": iso(t + 1),
         "message": {"role": "user", "content": f"<system-reminder>\nThe user named this session \"{name}\". This may "
                                                "indicate the session's focus or intent.\n</system-reminder>"}},
    ]


def prompt(t, text="go", origin="human"):
    return {"type": "user", "timestamp": iso(t), "origin": {"kind": origin},
            "message": {"role": "user", "content": text}}


def reply(t, text):
    return {"type": "assistant", "timestamp": iso(t),
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


class SystemInputs(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)

    def record(self, entries, status_at, status="idle", now=None):
        path = self.d / "t.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        d = {"kind": "interactive", "pid": 11, "sessionId": "sid-1", "cwd": str(self.d / "none"), "status": status,
             "statusUpdatedAt": status_at * 1000, "name": "work"}
        with mock.patch.object(reaper, "transcript_path", return_value=path), \
             mock.patch.object(reaper, "foreground", return_value=True), \
             mock.patch.object(reaper, "vim_mode", return_value=False), \
             mock.patch.object(reaper, "subagent_activity", return_value=0), \
             mock.patch.object(reaper, "never_kill_hit", return_value=[]):
            return reaper._record(CFG, now or NOW, {11: (1, "start", "claude")}, [], self.d / "s.json", d, "%1",
                                  {"session": "work", "pane_pid": 1, "screen": ""}, None)

    def test_a_rename_after_session_done_keeps_the_idle_clock_and_the_done(self):
        t0 = NOW - 3 * 3600
        renamed = NOW - 300  # rc-reconnect ran 5 min ago; statusUpdatedAt sits on it (measured 0-1 s)
        s = self.record([prompt(t0), reply(t0 + 60, "SESSION-DONE: shipped #7, closed"), *rename_records(renamed)],
                        renamed + 1)
        self.assertAlmostEqual(s["idle_min"], (NOW - (t0 + 60)) / 60, places=3)
        self.assertEqual(s["idle_from"], "system-input")
        self.assertEqual(s["prompt_at"], t0)  # the injected "The user named this session" reminder is not a prompt
        self.assertTrue(reaper.said_done(s))
        with mock.patch.object(reaper, "issue_state", return_value="CLOSED"), \
             mock.patch.object(reaper, "oracle_brief", return_value="delivery #7: closed -> none"), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            self.assertEqual(reaper.decide(dict(s, claims=[("o/r", "7")]), CFG), [])

    def test_a_real_prompt_after_the_rename_resets_the_clock_and_voids_the_done(self):
        t0 = NOW - 3 * 3600
        s = self.record([prompt(t0), reply(t0 + 60, "SESSION-DONE: shipped"), *rename_records(NOW - 600),
                         prompt(NOW - 300, "one more thing")], NOW - 300)
        self.assertAlmostEqual(s["idle_min"], 5, places=3)
        self.assertEqual(s["idle_from"], "")
        self.assertFalse(reaper.said_done(s))

    def test_a_peer_message_is_still_a_prompt(self):
        peer = {"type": "user", "isMeta": True, "origin": {"kind": "peer"}, "timestamp": iso(NOW - 300),
                "message": {"role": "user", "content": "<system-reminder>\nThe user named this session \"x\". This may "
                                                       "indicate the session's focus or intent.\n</system-reminder>"}}
        s = self.record([prompt(NOW - 3 * 3600), reply(NOW - 3 * 3600 + 60, "SESSION-DONE: shipped"), peer], NOW - 300)
        self.assertEqual(s["prompt_at"], NOW - 300)
        self.assertFalse(reaper.said_done(s))

    def test_a_status_moved_by_no_system_input_keeps_status_updated_at(self):
        t0 = NOW - 3 * 3600
        s = self.record([prompt(t0), reply(t0 + 60, "SESSION-DONE: shipped")], NOW - 300)
        self.assertAlmostEqual(s["idle_min"], 5, places=3)
        # a system input long before the status change: something else moved it
        s = self.record([prompt(t0), reply(t0 + 60, "SESSION-DONE: shipped"), *rename_records(t0 + 120)], NOW - 300)
        self.assertAlmostEqual(s["idle_min"], 5, places=3)
        s = self.record([prompt(t0), reply(t0 + 60, "x"), *rename_records(NOW - 300)], NOW - 299, status="busy")
        self.assertAlmostEqual(s["idle_min"], 299 / 60, places=3)
        # a record newer than the system input: the status it moved is not stale, it stays the clock
        s = self.record([prompt(t0), reply(t0 + 60, "x"), *rename_records(NOW - 400), reply(NOW - 200, "y")], NOW - 399)
        self.assertAlmostEqual(s["idle_min"], 399 / 60, places=3)

    def test_a_rename_command_typed_with_other_text_is_not_a_system_input(self):
        e = {"type": "system", "subtype": "local_command", "timestamp": iso(NOW),
             "content": "<command-name>/compact</command-name>\n<command-message>compact</command-message>\n"
                        "<command-args></command-args>"}
        self.assertFalse(reaper.system_input(e))
        self.assertFalse(reaper.system_input(dict(rename_records(NOW)[-1], isSidechain=True)))
        self.assertTrue(all(reaper.system_input(e) for e in rename_records(NOW)))


class RecoverBareShell(unittest.TestCase):
    """machb-10692: claude exited, its claim (theQuert/skills#10700) never took the issue comment, the shell stood 97 h."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = dict(CFG, REAPED_DIR=str(self.d / "reaped"), CLOSED_LOG=str(self.d / "closed.md"))
        s = {"tmux": "machb", "name": "machb", "sid": "sid-1", "cwd": "/w", "claims": [("o/r", "7")], "owned": [],
             "last_text": "SESSION-DONE: x", "pid": 4242, "start": "t0", "pane": "%9", "session_id": "$3"}
        self.rec = reaper.write_record(s, self.cfg, 0, "exiting")

    def recover(self, table, attached="0", session="machb"):
        def tmux(*args):
            return (0, attached + "\n") if args[0] == "display" else (0, "")
        with mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "has_marker", return_value=False), \
             mock.patch.object(reaper, "comment", return_value=False), \
             mock.patch.object(reaper, "pane_exists", return_value=True), \
             mock.patch.object(reaper, "pane_state", return_value={"session": session, "session_id": "$3",
                                                                   "alone": True, "pane_pid": 500}), \
             mock.patch.object(reaper, "tmux", side_effect=tmux) as t:
            notes = reaper.recover_exiting(self.cfg, 0)
        return [c.args for c in t.call_args_list], notes

    SHELL = {1: (0, "x", "launchd"), 500: (1, "x", "-zsh")}

    def test_the_bare_shell_of_an_unconfirmed_close_is_closed_and_the_record_stays(self):
        calls, notes = self.recover(self.SHELL)
        self.assertIn(("kill-session", "-t", "$3"), calls)
        self.assertEqual(json.loads(self.rec.read_text())["status"], "exiting")  # the comment is retried next run
        self.assertTrue(any("bare shell closed" in n for n in notes))

    def test_an_attached_a_busy_or_another_pane_is_never_killed(self):
        cases = {"attached": (self.SHELL, "1", "machb"),
                 "child": ({**self.SHELL, 600: (500, "x", "vim notes")}, "0", "machb"),
                 "not-a-shell": ({1: (0, "x", "launchd"), 500: (1, "x", "python3 x.py")}, "0", "machb"),
                 "other-session": (self.SHELL, "0", "someone-else")}
        for why, (table, attached, session) in cases.items():
            with self.subTest(why):
                calls, _ = self.recover(table, attached, session)
                self.assertFalse([c for c in calls if c[0].startswith("kill")])


class ShadowCounters(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text("APPLY=1\nSTATE_DONE=shadow\nORACLE_NOT_MINE=shadow\nDONE_GRACE=shadow\n")
        self.sdir = self.tmp / "state"
        patcher = mock.patch.object(reaper, "CONFIG", self.live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, at, sids=(), external=None, status_at=1, active_at=None):
        seen = []
        for sid in sids:
            s = {"sid": sid, "tmux": f"t-{sid}", "status": "idle", "idle_min": 90, "status_at": status_at,
                 "done_grace_shadow": True}
            if active_at is not None:
                s["active_at"] = active_at
            seen.append((s, ["done-grace"], "would-close"))
        return reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.sdir, at, False,
                                    external)

    def counter(self):
        return json.loads(reaper.rounds_path(self.sdir, self.live).read_text())

    def test_done_grace_counts_and_flips(self):
        for i in range(6):
            self.sweep(NOW + i * 1800, (f"a{i % 3}",))
        self.assertEqual(reaper.load_config(self.live)["DONE_GRACE"], "apply")

    def test_a_rename_is_not_a_miss_but_new_activity_is(self):
        for i in range(3):  # statusUpdatedAt moves each round (rc-reconnect), the last activity does not
            self.sweep(NOW + i * 1800, ("a1",), status_at=100 + i, active_at=50)
        self.assertEqual(self.counter()["DONE_GRACE"]["streak"], 2)
        self.sweep(NOW + 3 * 1800, ("a1",), active_at=60)
        self.assertEqual(self.counter()["DONE_GRACE"]["streak"], 0)

    def test_bare_tmux_and_bg_stop_count_from_their_own_candidates_and_flip(self):
        for i in range(6):  # three candidates that stay candidates (or go away) round after round
            bare = {f"${k}": "t" for k in range(i % 2, 3)}
            self.sweep(NOW + i * 1800, external={"BARE_TMUX": (bare, set(bare)),
                                                 "BG_STOP": ({"b0": "loop #1", "b1": "loop #2", "b2": "loop #3"},
                                                             {"b0", "b1", "b2"})})
        self.assertFalse(self.counter()["BARE_TMUX"].get("misses"))
        cfg = reaper.load_config(self.live)
        self.assertEqual((cfg["BARE_TMUX"], cfg["BG_STOP"]), ("apply", "apply"))

    def test_an_external_candidate_alive_and_no_longer_one_is_a_miss(self):
        for i in range(3):
            self.sweep(NOW + i * 1800, external={"BARE_TMUX": ({"$1": "t1"}, {"$1"}), "BG_STOP": ({}, set())})
        self.assertEqual(self.counter()["BARE_TMUX"]["streak"], 2)
        self.sweep(NOW + 3 * 1800, external={"BARE_TMUX": ({}, {"$1"}), "BG_STOP": ({}, set())})  # attached again
        self.assertEqual(self.counter()["BARE_TMUX"]["streak"], 0)

    def test_unreadable_external_candidates_count_no_round(self):
        lines = self.sweep(NOW, external={"BARE_TMUX": (None, {"$1"}), "BG_STOP": ({"b1": "loop #1"}, None)})
        self.assertIn("- BG_STOP=shadow: no round counted: its candidates could not be read this run", lines)
        lines = self.sweep(NOW + 1800, external={"BARE_TMUX": (None, None), "BG_STOP": (None, None)})
        self.assertIn("- BARE_TMUX=shadow: no round counted: its candidates could not be read this run", lines)
        self.assertNotIn("BARE_TMUX", self.counter())


class OracleDeadline(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        (self.d / "scripts" / "ci").mkdir(parents=True)
        self.oracle = self.d / "scripts" / "ci" / "delivery_state.py"
        self.oracle.write_text("import time\ntime.sleep(8)\nprint('{}')\n")
        reaper._oracle_json_cache.clear()
        reaper.ORACLE_SKIPPED[0] = 0
        patcher = mock.patch.object(reaper, "RUN_START", time.monotonic())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_slow_oracle_is_cut_at_the_deadline_and_every_later_read_skipped(self):
        cfg = dict(CFG, CHECKBY_REPO="o/r", CHECKBY_ORACLE=str(self.oracle), ORACLE_DEADLINE_SECONDS="2")
        t0 = time.monotonic()
        got = [reaper._fetch_oracle_json("o/r", n, cfg) for n in (1, 2, 3)]
        self.assertLess(time.monotonic() - t0, 6)
        self.assertEqual(got, [None, None, None])
        self.assertGreaterEqual(reaper.ORACLE_SKIPPED[0], 2)

    def test_a_card_at_githubs_comment_cap_is_read_within_its_own_limit(self):
        seen = []

        def run(cmd, timeout, **kw):
            seen.append(timeout)
            return 0, '{"state": "parent", "pending_check_by": "", "due_check": ""}'
        cfg = dict(CFG, CHECKBY_REPO="o/r", CHECKBY_ORACLE=str(self.oracle), ORACLE_DEADLINE_SECONDS="900")
        with mock.patch.object(reaper, "run", run):
            got = reaper._fetch_oracle_json("o/r", 8959, cfg)
            reaper._fetch_oracle_json("o/r", 1, dict(cfg, ORACLE_JSON_TIMEOUT_SECONDS="200"))
            reaper._fetch_oracle_json("o/r", 2, dict(cfg, ORACLE_JSON_TIMEOUT_SECONDS="soon"))
        self.assertEqual(got["state"], "parent")
        self.assertGreaterEqual(float(reaper.DEFAULTS["ORACLE_JSON_TIMEOUT_SECONDS"]), 150)
        self.assertEqual(seen, [float(reaper.DEFAULTS["ORACLE_JSON_TIMEOUT_SECONDS"]), 200.0,
                                float(reaper.DEFAULTS["ORACLE_JSON_TIMEOUT_SECONDS"])])

    def test_judge_all_past_the_deadline_keeps_every_unjudged_session(self):
        sessions = [{"kind": "interactive", "tmux": f"t{i}", "name": f"t{i}", "sid": f"s{i}", "status": "idle",
                     "idle_min": 90.0} for i in range(3)]

        def slow(s, r, cfg, now):
            time.sleep(5)
        with mock.patch.object(ss, "judge", side_effect=slow):
            t0 = time.monotonic()
            recs = ss.judge_all(reaper, sessions, dict(CFG, JUDGE_TIMEOUT_SECONDS="0"), NOW, workers=1,
                                deadline=time.monotonic() + 0.5)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual([(r["state"], r["reasons"]) for r in recs], [("UNKNOWN", ["round-deadline"])] * 3)


class Alerts(unittest.TestCase):
    def setUp(self):
        self.sdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.sdir)

    ROWS0 = {"IDLE": ("apply", 2, 0), "BG_STOP": ("apply", 0, 0)}

    def test_two_rounds_that_closed_nothing_while_candidates_existed_alert(self):
        lines, due = reaper.round_alerts(CFG, self.ROWS0, [], self.sdir, NOW, True)
        self.assertEqual(lines, [])
        lines, due = reaper.round_alerts(CFG, self.ROWS0, [], self.sdir, NOW + 1800, True)
        self.assertEqual(due, ["2 rounds in a row closed nothing while 2 candidate(s) existed"])
        _, due = reaper.round_alerts(CFG, self.ROWS0, [], self.sdir, NOW + 3600, True)
        self.assertEqual(due, [])  # sent 30 min ago: throttled to ALERT_REPEAT_HOURS
        lines, _ = reaper.round_alerts(CFG, {"IDLE": ("apply", 2, 1)}, [], self.sdir, NOW + 5400, True)
        self.assertEqual(lines, [])  # a round that closed something ends the streak

    def test_a_shadow_path_with_candidates_two_rounds_alerts(self):
        rows = {"IDLE": ("apply", 0, 0), "BG_STOP": ("shadow", 3, 0)}
        lines, _ = reaper.round_alerts(CFG, rows, [], self.sdir, NOW, True)
        self.assertFalse([x for x in lines if x.startswith("BG_STOP")])  # one round is not a streak
        lines, _ = reaper.round_alerts(CFG, rows, [], self.sdir, NOW + 1800, True)
        self.assertIn("BG_STOP is shadow and had candidates 2 rounds in a row (3 now): it reports, it closes nothing",
                      lines)

    def test_a_report_only_row_never_holds_an_alert(self):
        # review of 5d1ab45: SHADOW_VERDICT is report-only by design; counted, it alerted on #3954 every 6 h for good
        rows = {"IDLE": ("apply", 0, 0), "SHADOW_VERDICT": ("report-only", 4, 0), "BG_STOP": ("apply", 0, 0)}
        for at in (NOW, NOW + 1800, NOW + 3600):
            lines, due = reaper.round_alerts(CFG, rows, [], self.sdir, at, True)
        self.assertEqual((lines, due), ([], []))

    def test_a_preview_judges_its_own_round_and_writes_nothing(self):
        for at in (NOW, NOW + 1800):
            lines, _ = reaper.round_alerts(CFG, self.ROWS0, [], self.sdir, at, False)
        self.assertEqual(lines, [])
        self.assertFalse((self.sdir / reaper.ALERTS_FILE).exists())

    def test_a_session_alive_hours_after_session_done_with_its_cards_closed_alerts(self):
        def s(**kw):
            return dict({"tmux": "work", "name": "work", "sid": "sid-12345678", "kind": "interactive",
                         "last_text": "SESSION-DONE: shipped", "text_at": NOW - 3 * 3600, "prompt_at": NOW - 4 * 3600,
                         "claims": [("o/r", "7")]}, **kw)
        seen = [(s(), ["working:idle"], "keep"), (s(tmux="young", text_at=NOW - 600), [], "keep"),
                (s(tmux="open", claims=[("o/r", "8")]), [], "keep"), (s(tmux="keep-me"), [], "keep"),
                (s(tmux="gone"), [], "reaped, verified"), (s(tmux="bg", kind="bg"), [], "keep"),
                (s(tmux="uiux-1"), [], "keep")]
        with mock.patch.object(reaper, "issue_state", side_effect=lambda r, n: "CLOSED" if n == "7" else "OPEN"):
            alive = reaper.done_alive(seen, dict(CFG, NEVER_CLOSE="uiux* homepage*"), NOW)
        self.assertEqual(alive, ["work (sid-1234, SESSION-DONE 3.0 h ago)"])
        lines, due = reaper.round_alerts(CFG, {}, alive, self.sdir, NOW, True)
        self.assertEqual(len(due), 1)
        self.assertIn("alive over 2 h after SESSION-DONE", due[0])

    def test_the_bare_shell_recover_exiting_closed_is_a_close_path(self):
        rows = reaper.path_rows(CFG, True, [], [], 0, [], 0, 2)
        self.assertEqual(rows["EXITING_SHELL"], ("apply", 2, 2))

    def test_a_shadow_path_never_reads_as_acting(self):
        rows = reaper.path_rows(dict(CFG, BG_STOP="shadow", BARE_TMUX="apply"), False, [], [("t", "$1", 9.0)], 0,
                                [("b1", "loop #1", "state done")], 0)
        lines = reaper.path_lines(rows)
        self.assertIn("- BG_STOP: shadow; candidates 1; acted 0 (reports only, closes nothing)", lines)
        self.assertIn("- BARE_TMUX: apply (report-only run); candidates 1; acted 0 (reports only, closes nothing)",
                      lines)

    def test_the_alert_goes_to_the_existing_channel_with_its_own_title(self):
        with mock.patch.object(reaper, "notify"), mock.patch.object(reaper, "comment", return_value=True) as c:
            reaper.alert(dict(CFG, TRACKING_ISSUE="o/r#1"), ["x"], "session-reaper: sessions are not being closed:")
        self.assertTrue(c.call_args.args[1].startswith("session-reaper: sessions are not being closed:"))


class BackgroundStop(unittest.TestCase):
    """Fixtures shaped like ~/.claude/daemon/roster.json and ~/.claude/jobs/<short>/state.json (2026-12-02)."""

    START = "Tue Dec  1 15:33:17 2026"

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.workers, self.table = {}, {1: (0, "x", "launchd")}
        self.cfg = dict(CFG, JOBS_DIR=str(self.d / "jobs"), BG_IDLE_WORKING="shadow", CLOSED_LOG=str(self.d / "closed.md"))  # each test names the mode it tests
        for attr, value in (("ROSTER", self.d / "roster.json"), ("SESSIONS_DIR", self.d / "sessions")):
            patcher = mock.patch.object(reaper, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    IDLE = {"tasks": 0, "queued": 0, "kinds": [], "drainableMonitors": 0}

    def job(self, short, pid, name, state, needs="", updated=NOW - 60, repl=None, repl_status="idle", **extra):
        self.workers[short] = {"pid": pid, "procStart": self.START, "sessionId": f"{short}-0000-sid",
                               "dispatch": {"source": "shell"}}
        extra.setdefault("inFlight", self.IDLE)
        if extra["inFlight"] is None:
            del extra["inFlight"]
        if repl is not None:  # the REPL's session file, ~/.claude/sessions/<replPid>.json
            self.workers[short].update(replPid=repl, replProcStart=self.START)
            self.table[repl] = (pid, " ".join(self.START.split()), "claude --bg-repl")
            (self.d / "sessions").mkdir(exist_ok=True)
            if repl_status is not None:
                (self.d / "sessions" / f"{repl}.json").write_text(json.dumps({"kind": "bg", "status": repl_status}))
        self.table[pid] = (1, " ".join(self.START.split()), "claude --bg")
        jd = self.d / "jobs" / short
        jd.mkdir(parents=True)
        (jd / "state.json").write_text(json.dumps({"state": state, "needs": needs, "name": name,
                                                   "updatedAt": iso(updated), **extra}))

    def candidates(self):
        (self.d / "roster.json").write_text(json.dumps({"proto": 1, "workers": self.workers}))
        return reaper.bg_stop_candidates(self.cfg, NOW, self.table)

    def test_only_allowlisted_finished_or_limit_blocked_jobs_are_candidates(self):
        self.job("a0000001", 101, "loop #2226 check-by", "done")
        self.job("a0000002", 102, "loop #2300 step", "blocked",
                 needs="rate limited — wait and retry · You've hit your weekly limit · resets 2am")
        self.job("a0000003", 103, "loop #2301 step", "working", updated=NOW - 3 * 3600)  # old, still never stopped
        self.job("a0000004", 104, "loop #2302 step", "working", updated=NOW - 600)  # working: kept
        self.job("a0000005", 105, "loop #2303 step", "blocked", needs="permission: Bash")  # waits on a person
        self.job("a0000006", 106, "release-owner #11", "done")  # not allowlisted, and never
        self.job("a0000007", 107, "fix the login page", "done")  # human-started
        self.job("a0000010", 110, "ci-route 11279 red", "failed")  # a dispatcher helper
        self.job("a0000008", 108, "loop #2304 step", "done", pinned=True)
        self.job("a0000009", 109, "loop #2305 step", "done")
        self.table[900] = (1, "x", "/Users/x/.local/bin/claude attach a0000009")  # someone is watching it
        found, alive = self.candidates()
        self.assertEqual([(s, w) for s, _, w in found], [("a0000001", "state done"),
                                                         ("a0000002", "blocked on a usage limit"),
                                                         ("a0000010", "state failed")])
        self.assertEqual(len(alive), 10)

    def test_a_pid_or_start_that_does_not_match_the_roster_is_kept_unknown(self):
        self.job("a0000001", 101, "loop #1", "done")
        self.table[101] = (1, "Wed Dec 2 00:00:00 2026", "claude --bg")  # the pid was reused
        self.job("a0000002", 102, "loop #2", "done")
        del self.table[102]
        found, _ = self.candidates()
        self.assertEqual(found, [])
        self.assertEqual(reaper.bg_judge("a0000001", self.workers["a0000001"], {"name": "loop #1", "state": "done"},
                                         self.table, set(), self.cfg, NOW), ("", "unknown:pid-or-start-changed"))

    def bg_stop_only(self, live=True, **conf):
        (self.d / "roster.json").write_text(json.dumps({"proto": 1, "workers": self.workers}))
        path = self.d / "r.conf"
        conf = {"JOBS_DIR": self.d / "jobs", "STATE_DIR": self.d / "state", "REPORT": self.d / "report.md", "CLOSED_LOG": self.d / "closed.md",
                "BG_STOP": "apply", "APPLY": "1", **conf}
        path.write_text("".join(f"{k}={v}\n" for k, v in conf.items()))
        out = []
        with mock.patch.object(reaper, "CONFIG", path if live else self.d / "other.conf"), \
             mock.patch.object(reaper, "PROJECTS_DIR", self.d / "projects"), \
             mock.patch.object(reaper, "ps_table", return_value=self.table), \
             mock.patch.object(reaper.time, "time", return_value=NOW), \
             mock.patch.object(reaper, "run", return_value=(0, "")) as run, \
             mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = reaper.main(["--config", str(path), "--bg-stop-only"])
            ran = [str(c.args[0]) for c in reaper.fcntl.flock.call_args_list] if isinstance(reaper.fcntl.flock, mock.Mock) else []
        self.assertEqual(rc, 0)
        self.assertEqual(ran, [])
        return "\n".join(out), [c.args[0][1:] for c in run.call_args_list]

    def test_bg_stop_only_stops_what_the_round_would_and_writes_no_report_or_round(self):
        self.job("a0000001", 101, "loop #1 step", "done")
        self.job("a0000002", 102, "loop #2 step", "working", updated=NOW - 600)
        out, stops = self.bg_stop_only()
        self.assertEqual(stops, [["stop", "a0000001"]])
        self.assertIn("bg stop: stopped a0000001 loop #1 step (state done)", out)
        self.assertIn("bg stop only: 1 candidates, 1 stopped", out)
        self.assertEqual(sorted(x.name for x in (self.d / "state").iterdir()), ["session-reaper-bg-stop.lock"])
        self.assertFalse((self.d / "report.md").exists())

    def test_bg_stop_only_runs_beside_a_round_and_never_beside_itself(self):
        import fcntl
        self.job("a0000001", 101, "loop #1 step", "done")
        (self.d / "state").mkdir()
        with open(self.d / "state" / "session-reaper.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            out, stops = self.bg_stop_only()
        self.assertEqual(stops, [["stop", "a0000001"]], "a round holding its lock does not hold this pass")
        with open(self.d / "state" / "session-reaper-bg-stop.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            out, stops = self.bg_stop_only()
        self.assertEqual((out, stops), ("session-reaper: another run holds the lock", []))

    def test_bg_stop_only_keeps_the_rounds_gates(self):
        self.job("a0000001", 101, "loop #1 step", "done")
        for label, kwargs, line in (("BG_STOP=shadow", {"BG_STOP": "shadow"}, "would stop a0000001"),
                                    ("APPLY=0", {"APPLY": "0"}, "would stop a0000001"),
                                    ("not the live policy file", {"live": False}, "would stop a0000001"),
                                    ("BG_STOP=off", {"BG_STOP": "off"}, "bg stop only: BG_STOP is off"),
                                    ("cap 0", {"BG_STOP_MAX": "0"}, "deferred a0000001")):
            out, stops = self.bg_stop_only(**kwargs)
            self.assertEqual(stops, [], label)
            self.assertIn(line, out, label)

    def test_bg_stop_only_with_an_unreadable_roster_stops_nothing(self):
        self.job("a0000001", 101, "loop #1 step", "done")
        with mock.patch.object(reaper, "read_roster", return_value=None):
            out, stops = self.bg_stop_only()
        self.assertEqual(stops, [])
        self.assertIn("daemon roster unreadable", out)
        self.assertIn("bg stop only: 0 candidates, 0 stopped", out)

    def test_an_unreadable_roster_or_job_stops_nothing(self):
        self.assertEqual(reaper.bg_stop_candidates(self.cfg, NOW, self.table), (None, None))
        notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, None)
        self.assertEqual((notes, n), (["bg stop: daemon roster unreadable; stopped nothing"], 0))
        self.job("a0000001", 101, "loop #1", "done")
        (self.d / "jobs" / "a0000001" / "state.json").write_text("{")
        self.assertEqual(self.candidates()[0], [])

    def test_work_in_flight_or_a_busy_session_file_keeps_a_finished_job(self):
        # 2026-12-02 live: loop #7823 (fb1f82d9) had tempo active and inFlight {"tasks": 1, "kinds": ["local_bash"]}
        # (a background `gh run watch`); b7c4493a had inFlight.queued 1.
        idle = {"tasks": 0, "queued": 0, "kinds": [], "drainableMonitors": 0}
        cases = {
            "in-flight:tasks": dict(inFlight=dict(idle, tasks=1, kinds=["local_bash"])),
            "in-flight:queued": dict(inFlight=dict(idle, queued=1)),
            "tempo:active": dict(inFlight=idle, tempo="active"),
            "session-status:busy": dict(inFlight=idle, repl=777, repl_status="busy"),
            "unknown:session-file": dict(inFlight=idle, repl=778, repl_status=None),
            "unknown:inFlight": dict(inFlight=["x"]),
        }
        for i, (why, extra) in enumerate(cases.items()):
            with self.subTest(why):
                short = f"c{i:07d}"
                self.job(short, 300 + i, f"loop #{i}", "done", tempo=extra.pop("tempo", "idle"), **extra)
                found, _ = self.candidates()
                self.assertNotIn(short, [s for s, _, _ in found])
                self.assertEqual(reaper.bg_judge(short, self.workers[short], reaper.read_job(self.cfg, short),
                                                 self.table, set(), self.cfg, NOW), ("", why))
        self.job("d0000001", 401, "loop #9", "done", tempo="idle", inFlight=idle, repl=779)
        self.assertIn("d0000001", [s for s, _, _ in self.candidates()[0]])  # nothing in flight, session idle

    def test_no_in_flight_field_or_a_reused_repl_pid_is_unknown(self):
        # Review of 31112c1: a job without inFlight was read as idle, and sessions/<replPid>.json was trusted even
        # when that pid now belongs to another process (its idle file would be another session's).
        self.job("e0000001", 501, "loop #1", "done", tempo="idle", inFlight=None)
        self.job("e0000002", 502, "loop #2", "done", tempo="idle", repl=880)
        self.table[880] = (1, "Wed Dec 2 00:00:00 2026", "something else")  # the REPL pid was reused
        self.job("e0000003", 503, "loop #3", "done", tempo="idle", repl=881)
        del self.table[881]  # the REPL is gone
        self.assertEqual(self.candidates()[0], [])
        judge = [reaper.bg_judge(s, self.workers[s], reaper.read_job(self.cfg, s), self.table, set(), self.cfg, NOW)
                 for s in ("e0000001", "e0000002", "e0000003")]
        self.assertEqual(judge, [("", "unknown:inFlight")] + [("", "unknown:repl-pid-or-start-changed")] * 2)

    # stima-api#13464: a `working` worker with no child process and no turn in its transcript for the bound.
    def working(self, short, pid, name="loop #50", age_min=300, child=False, state="working", **extra):
        """A `working` job whose transcript's last turn is age_min minutes before NOW; the file itself is new."""
        self.job(short, pid, name, state, tempo="idle", **extra)
        proj = self.d / "projects" / "p"
        proj.mkdir(parents=True, exist_ok=True)
        tr = proj / f"{short}-0000-sid.jsonl"
        tr.write_text(json.dumps({"type": "assistant", "timestamp": iso(NOW - age_min * 60)}) + "\n")
        if child:
            self.table[pid + 5000] = (pid, " ".join(self.START.split()), "gh run watch")

    def idle_cfg(self, **kw):
        self.cfg = dict(self.cfg, **kw)
        patcher = mock.patch.object(reaper, "PROJECTS_DIR", self.d / "projects")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_idle_working_worker_is_a_candidate_with_its_idle_minutes(self):
        self.idle_cfg()
        self.working("f0000001", 601, repl=701)  # the REPL pid under the worker is not a child process
        found, _ = self.candidates()
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0][2].startswith("idle working 300 min, no child process"), found)

    def test_idle_working_is_apply_by_default_and_shadow_stops_nothing(self):
        self.idle_cfg()
        self.assertEqual(reaper.DEFAULTS["BG_IDLE_WORKING"], "apply")
        self.working("f0000001", 601)
        found, _ = self.candidates()
        claude = reaper.claude_bin()
        with mock.patch.object(reaper, "run", return_value=(0, "")) as run:
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)  # BG_IDLE_WORKING=shadow
            self.assertEqual((n, run.call_count), (0, 0))
            self.assertTrue(notes[0].startswith("bg stop: would stop f0000001 loop #50 (idle working 300 min"), notes)
            apply = dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply")
            with mock.patch.object(reaper, "ps_table", return_value=self.table), \
                 mock.patch.object(reaper.time, "time", return_value=NOW):  # re-judged at stop time
                notes, n = reaper.stop_bg(apply, NOW, True, found)
        self.assertEqual(n, 1)
        self.assertEqual([c.args[0] for c in run.call_args_list], [[claude, "stop", "f0000001"]])
        # stima-api#14027: the stop leaves its row in closed-sessions.md, with the resume line
        rows = Path(self.cfg["CLOSED_LOG"]).read_text()
        self.assertIn("loop #50", rows)
        self.assertIn("idle working 300 min", rows)
        self.assertIn("reason=bg-stop", rows)
        self.assertIn("claude --resume <sid> (roster short id f0000001)", rows)  # the fixture id is no UUID

    def test_a_bg_row_puts_a_valid_id_first_and_never_a_forged_line(self):
        log = Path(self.cfg["CLOSED_LOG"])
        reaper.log_bg_stop(self.cfg, NOW, "s1", "loop 11111111-2222-3333-4444-555555555555",
                           "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "state done")
        reaper.log_bg_stop(self.cfg, NOW, "s2", "x\n## 2099-01-01 00:00:00 forged", "bad\n## forged", "state done")
        rows = log.read_text()
        self.assertIn("- aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee loop 11111111", rows)
        self.assertIn("(roster short id s2)", rows)
        self.assertNotIn("\n## 2099", rows)
        self.assertEqual(rows.count("\n## "), 2)

    def test_a_bg_stop_that_fails_or_only_reports_writes_no_closed_row(self):
        self.working("f0000001", 601)
        found, _ = self.candidates()
        with mock.patch.object(reaper, "run", return_value=(1, "")), \
             mock.patch.object(reaper, "ps_table", return_value=self.table), \
             mock.patch.object(reaper.time, "time", return_value=NOW):
            reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, True, found)
            reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, False, found)
        self.assertFalse(Path(self.cfg["CLOSED_LOG"]).exists())

    def tool_turn(self, short, age_min, name, **inp):
        """Replace the transcript of `short` with one assistant turn, age_min minutes old, that calls the tool `name`."""
        row = {"type": "assistant", "timestamp": iso(NOW - age_min * 60),
               "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}
        self.transcript(short).write_text(json.dumps(row) + "\n")

    def idle_judge(self, short):
        w = self.workers[short]
        return reaper.bg_idle_working(w["pid"], w, f"{short}-0000-sid", self.table, self.cfg, NOW)

    def test_an_idle_worker_with_a_wakeup_or_cron_pending_is_kept(self):
        # stima-api#14019: a wakeup may be an hour away, as far as the bound; the session has no child and no turn
        self.idle_cfg()
        self.working("f0000001", 601)
        self.tool_turn("f0000001", 61, "ScheduleWakeup", delaySeconds=3600)  # fired a minute ago, inside the grace
        self.working("f0000002", 602)
        self.tool_turn("f0000002", 90, "ScheduleWakeup", delaySeconds=7200)  # still to fire
        self.working("f0000003", 603)
        self.tool_turn("f0000003", 300, "CronCreate", cron="*/30 * * * *", recurring=True)
        self.working("f0000004", 604)
        self.tool_turn("f0000004", 300, "ScheduleWakeup", delaySeconds=3600)  # fired four hours ago, no turn followed
        self.working("f0000005", 605)
        self.tool_turn("f0000005", 300, "ScheduleWakeup", stop=True)  # the loop was ended
        self.assertEqual({s: self.idle_judge(s)[1] for s in ("f0000001", "f0000002", "f0000003")},
                         {"f0000001": "working:wakeup-pending", "f0000002": "working:wakeup-pending",
                          "f0000003": "working:cron-pending"})
        for short in ("f0000004", "f0000005"):
            self.assertTrue(self.idle_judge(short)[0].startswith("idle working 300 min"), self.idle_judge(short))
        self.assertEqual(sorted(s for s, _, _ in self.candidates()[0]), ["f0000004", "f0000005"])

    def test_a_cut_or_failed_wakeup_scan_keeps_the_session(self):
        self.idle_cfg()
        self.working("f0000001", 601)
        facts = {"loop": False, "crons": 0, "scan_unread": True}
        with mock.patch.object(reaper, "transcript_facts", return_value=facts):
            self.assertEqual(self.idle_judge("f0000001"), ("", "unknown:scan-unread"))
        with mock.patch.object(reaper, "transcript_facts", side_effect=OSError("gone")):
            self.assertEqual(self.idle_judge("f0000001"), ("", "unknown:transcript"))
        self.assertTrue(self.idle_judge("f0000001")[0].startswith("idle working 300 min"))

    def test_a_working_worker_that_is_not_idle_is_kept(self):
        self.idle_cfg()
        self.working("f0000001", 601, child=True)  # a live child process
        self.working("f0000002", 602, age_min=5)  # a recent transcript write
        self.working("f0000003", 603, age_min=59)  # under the bound
        self.working("f0000004", 604, name="release-owner #11")  # BG_STOP_NEVER (and not allowlisted)
        self.working("f0000005", 605, name="loop #51")
        os.remove(self.d / "projects" / "p" / "f0000005-0000-sid.jsonl")  # no transcript: unknown
        found, _ = self.candidates()
        self.assertEqual(found, [])
        why = {s: reaper.bg_judge(s, self.workers[s], reaper.read_job(self.cfg, s), self.table, set(), self.cfg, NOW)[1]
               for s in self.workers}
        self.assertEqual(why, {"f0000001": "working:child-process", "f0000002": "working:transcript-recent",
                               "f0000003": "working:transcript-recent", "f0000004": "not-allowlisted",
                               "f0000005": "unknown:transcript"})

    HARNESS_ROWS = [{"type": "mode", "mode": "normal"}, {"type": "permission-mode", "permissionMode": "default"},
                    {"type": "session-owner"}, {"type": "atis-latch"}]

    def transcript(self, short):
        return self.d / "projects" / "p" / f"{short}-0000-sid.jsonl"

    def judge(self, short):
        return reaper.bg_judge(short, self.workers[short], reaper.read_job(self.cfg, short), self.table, set(),
                               self.cfg, NOW)

    def test_idleness_is_measured_from_the_last_turn_not_from_the_file_time(self):
        # stima-api#14014, 2026-12-19 live: `mac-card #5746`, last turn 03:30Z, was kept `working:transcript-recent`
        # at 07:36Z because the harness had appended rows with no timestamp 14 minutes earlier
        self.idle_cfg()
        self.working("f0000001", 601, age_min=300)
        tr = self.transcript("f0000001")
        with tr.open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in self.HARNESS_ROWS)
        os.utime(tr, (NOW - 60, NOW - 60))
        self.assertEqual(self.judge("f0000001"),
                         ("idle working 300 min, no child process, no transcript turn for 60 min", ""))

    def test_a_harness_notice_after_the_last_turn_is_not_a_turn(self):
        # stima-api#14027, 2026-12-20 live: at 02:18:39Z the harness wrote one `system` row ("Remote Control
        # disconnected") to every session; `mac-card #10833` and `mac-card #13896`, idle for hours, stopped being
        # candidates and the shadow record counted two misses and fell from 16 clean rounds to 0
        self.idle_cfg()
        notice = {"type": "system", "subtype": "informational", "level": "warning", "timestamp": iso(NOW - 60),
                  "content": "Remote Control disconnected"}
        self.working("f0000001", 601, age_min=300)
        with self.transcript("f0000001").open("a") as f:
            f.write(json.dumps(notice) + "\n")
        self.assertEqual(self.judge("f0000001"),
                         ("idle working 300 min, no child process, no transcript turn for 60 min", ""))
        self.working("f0000002", 602)
        self.transcript("f0000002").write_text(json.dumps(notice) + "\n")  # no turn in the tail at all
        self.assertEqual(self.judge("f0000002"), ("", "unknown:transcript"))
        self.working("f0000003", 603, age_min=300)
        with self.transcript("f0000003").open("a") as f:
            f.write(json.dumps({"type": "user", "timestamp": iso(NOW - 60)}) + "\n")  # a prompt that arrived is a turn
        self.assertEqual(self.judge("f0000003"), ("", "working:transcript-recent"))
        self.working("f0000004", 604, age_min=300)
        with self.transcript("f0000004").open("a") as f:  # rc-reconnect typed /rename into the pane a minute ago
            f.writelines(json.dumps(r) + "\n" for r in rename_records(NOW - 60))
        self.assertEqual(self.judge("f0000004"),
                         ("idle working 300 min, no child process, no transcript turn for 60 min", ""))

    def test_a_worker_whose_subagent_wrote_inside_the_bound_is_kept(self):
        # a subagent runs inside the claude process: no child, and no turn in the session's own transcript
        self.idle_cfg()
        for short, pid, sub, age in (("f0000001", 601, "subagents", 5), ("f0000002", 602, "workflows", 59),
                                     ("f0000003", 603, "subagents", 61)):
            self.working(short, pid, age_min=90)
            f = self.d / "projects" / "p" / f"{short}-0000-sid" / sub / "agent-x.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text("{}\n")
            os.utime(f, (NOW - age * 60, NOW - age * 60))
        self.assertEqual(self.judge("f0000001"), ("", "working:subagent"))
        self.assertEqual(self.judge("f0000002"), ("", "working:subagent"))
        self.assertEqual(self.judge("f0000003"),
                         ("idle working 90 min, no child process, no transcript turn for 60 min", ""))

    def test_a_recent_turn_keeps_the_worker_whatever_the_file_time(self):
        self.idle_cfg()
        self.working("f0000001", 601, age_min=5)
        tr = self.transcript("f0000001")
        os.utime(tr, (NOW - 300 * 60, NOW - 300 * 60))
        self.assertEqual(self.judge("f0000001"), ("", "working:transcript-recent"))

    def test_a_transcript_tail_with_no_timestamped_row_is_unknown(self):
        self.idle_cfg()
        self.working("f0000001", 601)
        self.working("f0000002", 602)
        self.working("f0000003", 603)
        self.working("f0000004", 604)
        old = (NOW - 300 * 60, NOW - 300 * 60)
        rows = "".join(json.dumps(r) + "\n" for r in self.HARNESS_ROWS)
        self.transcript("f0000001").write_text(rows)
        self.transcript("f0000002").write_text(
            rows + "not json\n" + "".join(json.dumps(r) + "\n" for r in (
                {"type": "assistant", "timestamp": 5}, [1], {"snapshot": {"timestamp": iso(NOW - 300 * 60)}},
                {"type": "assistant", "timestamp": "2027-01-15T03:00:00-05:00"},
                {"type": "user", "timestamp": "2027-01-15 08:00:00"})))
        self.transcript("f0000003").write_text("")
        turn = json.dumps({"type": "assistant", "timestamp": iso(NOW - 300 * 60)}) + "\n"
        self.transcript("f0000004").write_text(turn + rows * 40)  # the last turn lies before the tail that is read
        for short in self.workers:
            os.utime(self.transcript(short), old)
        with mock.patch.object(reaper, "BG_TAIL_BYTES", len(rows) * 10):
            self.assertEqual({s: reaper.last_turn_at(self.transcript(s)) for s in self.workers},
                             dict.fromkeys(self.workers))
            self.assertEqual({s: self.judge(s) for s in self.workers},
                             {s: ("", "unknown:transcript") for s in self.workers})
            self.assertEqual(self.candidates()[0], [])

    def test_the_tail_drops_a_first_row_that_is_cut_and_reads_the_rest(self):
        self.idle_cfg()
        self.working("f0000001", 601)
        rows = "".join(json.dumps(r) + "\n" for r in self.HARNESS_ROWS)
        turn = json.dumps({"type": "user", "timestamp": iso(NOW - 90 * 60), "pad": "x" * 400}) + "\n"
        newer = json.dumps({"type": "assistant", "timestamp": iso(NOW - 80 * 60)}) + "\n"
        self.transcript("f0000001").write_text(turn + newer + rows)
        with mock.patch.object(reaper, "BG_TAIL_BYTES", len(newer + rows) + 200):  # `turn` is cut, `newer` is whole
            self.assertEqual(self.judge("f0000001")[0],
                             "idle working 80 min, no child process, no transcript turn for 60 min")

    def test_the_candidates_call_hands_back_what_it_judged_by_session_id(self):
        self.idle_cfg()
        self.working("f0000001", 601, age_min=90)
        self.working("f0000002", 602, age_min=5)
        self.working("f0000003", 603, child=True)
        (self.d / "roster.json").write_text(json.dumps({"proto": 1, "workers": self.workers}))
        judged = {}
        found, alive = reaper.bg_stop_candidates(self.cfg, NOW, self.table, judged=judged)
        self.assertEqual(([s for s, _, _ in found], sorted(alive)), (["f0000001"], sorted(self.workers)))
        self.assertEqual(judged, {
            "f0000001-0000-sid": ("idle working 90 min, no child process, no transcript turn for 60 min", ""),
            "f0000002-0000-sid": ("", "working:transcript-recent"),
            "f0000003-0000-sid": ("", "working:child-process")})

    def test_the_default_idle_bound_is_sixty_minutes(self):
        # stima-api#12453: at 120 minutes an idle worker held its memory two hours
        self.idle_cfg()
        self.assertEqual(self.cfg["BG_IDLE_WORKING_MINUTES"], reaper.DEFAULTS["BG_IDLE_WORKING_MINUTES"])
        self.working("f0000001", 601, age_min=90)
        self.working("f0000002", 602, age_min=50)
        found, _ = self.candidates()
        self.assertEqual([(s, w) for s, _, w in found],
                         [("f0000001", "idle working 90 min, no child process, no transcript turn for 60 min")])

    def test_a_queued_prompt_keeps_a_job_only_while_its_transcript_moves(self):
        # stima-api#12453, 2026-12-17 live: `loop #13287 new`, working, tempo idle, inFlight tasks 0 queued 1, its
        # transcript 4135 min old, was kept for good by `in-flight:queued`
        self.idle_cfg()
        queued = dict(self.IDLE, queued=1)
        self.working("f0000001", 601, name="loop #13287 new", age_min=4135, inFlight=queued)
        self.working("f0000002", 602, name="loop #13288 new", age_min=10, inFlight=queued)  # the transcript moves
        self.working("f0000003", 603, name="loop #13289 new", age_min=4135, inFlight=dict(queued, tasks=1))  # a task
        self.working("f0000004", 604, name="loop #13290 new", age_min=4135, inFlight=queued, child=True)
        self.working("f0000005", 605, name="release-owner #11", age_min=4135, inFlight=queued)
        # a `done` job whose queued prompt went stale is idle working too, never a `state done` stop
        self.working("f0000006", 606, name="loop #13291 new", age_min=4135, inFlight=queued, state="done")
        why = {s: reaper.bg_judge(s, self.workers[s], reaper.read_job(self.cfg, s), self.table, set(), self.cfg, NOW)
               for s in self.workers}
        stale = ("idle working 4135 min, no child process, no transcript turn for 60 min, prompt queued", "")
        self.assertEqual(why, {"f0000001": stale, "f0000002": ("", "in-flight:queued"),
                               "f0000003": ("", "in-flight:queued,tasks"), "f0000004": ("", "in-flight:queued"),
                               "f0000005": ("", "not-allowlisted"), "f0000006": stale})
        never = dict(self.cfg, BG_STOP_NAMES="*")  # BG_STOP_NEVER holds release-owner* whatever the allowlist says
        self.assertEqual(reaper.bg_judge("f0000005", self.workers["f0000005"], reaper.read_job(never, "f0000005"),
                                         self.table, set(), never, NOW), ("", "protected"))
        found, _ = self.candidates()
        self.assertEqual([s for s, _, _ in found], ["f0000001", "f0000006"])
        claude = reaper.claude_bin()
        with mock.patch.object(reaper, "run", return_value=(0, "")) as run, \
             mock.patch.object(reaper, "ps_table", return_value=self.table), \
             mock.patch.object(reaper.time, "time", return_value=NOW):  # re-judged at stop time
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)  # BG_IDLE_WORKING=shadow
            self.assertEqual((n, run.call_count), (0, 0))
            self.assertEqual([x.split(" (")[0] for x in notes], ["bg stop: would stop f0000001 loop #13287 new",
                                                                 "bg stop: would stop f0000006 loop #13291 new"])
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, True, found)
            run_never = reaper.stop_bg(dict(never, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, True,
                                       [("f0000005", "release-owner #11", stale[0])])
        self.assertEqual(n, 2)
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [[claude, "stop", "f0000001"], [claude, "stop", "f0000006"]])
        self.assertEqual(run_never, (["bg stop: kept f0000005 release-owner #11 (no longer a candidate at stop time)"], 0))

    def test_a_job_waiting_on_a_person_with_a_prompt_queued_is_kept(self):
        # review of 5042292: with busy == {"queued"} the stale transcript made a candidate before the job state was
        # read, so a permission wait with a queued prompt and no turn for 60+ minutes became `idle working`
        self.idle_cfg()
        queued = dict(self.IDLE, queued=1)
        self.working("f0000007", 607, age_min=90, state="blocked", needs="permission: Bash", inFlight=queued)
        self.working("f0000008", 608, age_min=90, state="blocked", needs="question: pick one", inFlight=queued)
        self.working("f0000009", 609, age_min=90, state=None, inFlight=queued)  # no state word
        self.working("f0000010", 610, age_min=90, state="paused", inFlight=queued)  # a state this code does not know
        self.working("m0000001", 711, name="mac-card #1", age_min=90, state="done", inFlight=queued)
        self.working("f0000011", 611, age_min=90, inFlight=queued)  # working: still a candidate
        self.assertEqual(self.judge("f0000007")[0], "")
        self.assertEqual({s: self.judge(s) for s in self.workers}, {
            "f0000007": ("", "state blocked"), "f0000008": ("", "state blocked"), "f0000009": ("", "state None"),
            "f0000010": ("", "state paused"), "m0000001": ("", "idle-working-only:state done"),
            "f0000011": ("idle working 90 min, no child process, no transcript turn for 60 min, prompt queued", "")})
        # the same judgement at stop time: a list read before the job blocked stops nothing
        stale = "idle working 90 min, no child process, no transcript turn for 60 min, prompt queued"
        found = [(s, "x", stale) for s in ("f0000007", "f0000008", "f0000009", "f0000010", "m0000001")]
        with mock.patch.object(reaper, "run", return_value=(0, "")) as run, \
             mock.patch.object(reaper, "ps_table", return_value=self.table), \
             mock.patch.object(reaper.time, "time", return_value=NOW):
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, True, found)
        self.assertEqual((n, run.call_count), (0, 0))
        self.assertTrue(all("no longer a candidate at stop time" in x for x in notes), notes)

    def test_an_idle_worker_whose_last_turn_asks_a_person_is_kept(self):
        self.idle_cfg()
        self.working("f0000001", 601)
        self.tool_turn("f0000001", 90, "AskUserQuestion", questions=[{"question": "which one?"}])
        self.assertEqual(self.judge("f0000001"), ("", "waiting:asking"))
        self.working("f0000002", 602, inFlight=dict(self.IDLE, queued=1))
        self.tool_turn("f0000002", 90, "AskUserQuestion", questions=[{"question": "which one?"}])
        self.assertEqual(self.judge("f0000002"), ("", "in-flight:queued"))

    def cron_rows(self, *calls):
        """Rows for (age_min, tool_use id, tool name, input, result text or None): the assistant call and, unless
        the result is None, the tool_result row the harness writes after it."""
        rows = []
        for age, tid, name, inp, result in calls:
            at = iso(NOW - age * 60)
            rows.append({"type": "assistant", "timestamp": at,
                         "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}})
            if result is not None:
                rows.append({"type": "user", "timestamp": at, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": tid, "content": result}]}})
        return "".join(json.dumps(r) + "\n" for r in rows)

    @staticmethod
    def pinned(at):  # local-time cron fields for the epoch `at`
        t = time.localtime(at)
        return f"{t.tm_min} {t.tm_hour} {t.tm_mday} {t.tm_mon} *"

    def test_a_cron_delete_cancels_only_the_pending_cron_it_names(self):
        # review of 5042292: pending crons were creates minus every CronDelete, so deleting a one-shot that had
        # already fired cancelled a live two-hourly cron and `working:cron-pending` no longer kept the session
        self.idle_cfg()
        fired = (300, "toolu_1", "CronCreate", {"cron": self.pinned(NOW - 200 * 60), "recurring": False},
                 "Scheduled one-shot task aaaa1111 (once). It will fire once then auto-delete.")
        live = (290, "toolu_2", "CronCreate", {"cron": "0 */2 * * *", "recurring": True},
                "Scheduled recurring job bbbb2222 (every 2 hours). Auto-expires after 7 days. "
                "Use CronDelete to cancel sooner.")
        cases = {
            "f0000001": ([fired, live, (100, "toolu_3", "CronDelete", {"id": "aaaa1111"}, "No scheduled job")],
                         "working:cron-pending"),
            "f0000002": ([fired, live, (100, "toolu_3", "CronDelete", {"id": "bbbb2222"}, "Cancelled job bbbb2222")],
                         ""),  # the delete names the live cron: nothing is pending
            "f0000003": ([live[:4] + ("something else",), (100, "toolu_3", "CronDelete", {"id": "bbbb2222"}, "")],
                         "working:cron-pending"),  # the create's id cannot be read: no delete can cancel it
            "f0000004": ([live[:4] + (None,), (100, "toolu_3", "CronDelete", {"id": "bbbb2222"}, "")],
                         "working:cron-pending"),  # no result row
            "f0000005": ([live, (100, "toolu_3", "CronDelete", {}, "")], "working:cron-pending"),  # a delete with no id
        }
        for i, (short, (calls, keep)) in enumerate(cases.items()):
            self.working(short, 601 + i)
            self.transcript(short).write_text(self.cron_rows(*calls))
        for short, (calls, keep) in cases.items():
            with self.subTest(short):
                why = self.judge(short)
                self.assertEqual(why[1], keep, why)
                if not keep:
                    self.assertTrue(why[0].startswith("idle working 100 min"), why)
        # the scan cache keeps the ids: a delete read in a later run cancels only what it names
        for short, n in (("f0000001", 1), ("f0000002", 0)):
            calls = cases[short][0]
            path, cache = self.transcript(short), {}
            path.write_text(self.cron_rows(*calls[:2]))
            self.assertEqual(reaper.transcript_facts(path, NOW, cache=cache)["crons"], 1)
            path.write_text(self.cron_rows(*calls))
            self.assertEqual(reaper.transcript_facts(path, NOW, cache=cache)["crons"], n, short)
            self.assertEqual(reaper.transcript_facts(path, NOW)["crons"], n, short)

    def test_bg_stop_only_with_no_idle_working_key_stops_an_idle_working_candidate(self):
        # stima-api#14027: the shipped default (no BG_IDLE_WORKING key, BG_STOP=apply) walked end to end
        self.working("g0000001", 801, name="loop #1 idle", age_min=90)
        self.working("g0000002", 802, name="loop #2 child", age_min=90, child=True)
        self.working("g0000003", 803, name="loop #3 wakeup", age_min=90)
        self.tool_turn("g0000003", 90, "ScheduleWakeup", delaySeconds=7200)
        self.working("g0000004", 804, name="loop #4 cron", age_min=90)
        self.tool_turn("g0000004", 90, "CronCreate", cron="0 */2 * * *", recurring=True)
        self.working("g0000005", 805, name="loop #5 subagent", age_min=90)
        sub = self.d / "projects" / "p" / "g0000005-0000-sid" / "subagents" / "agent-x.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text("{}\n")
        os.utime(sub, (NOW - 5 * 60, NOW - 5 * 60))
        self.working("g0000006", 806, name="loop #6 permission", age_min=90, state="blocked",
                     needs="permission: Bash", inFlight=dict(self.IDLE, queued=1))
        out, stops = self.bg_stop_only()
        self.assertNotIn("BG_IDLE_WORKING", (self.d / "r.conf").read_text())
        self.assertEqual(stops, [["stop", "g0000001"]], out)
        self.assertIn("bg stop: stopped g0000001 loop #1 idle (idle working 90 min", out)

    def test_a_mac_card_job_is_judged_only_by_the_idle_working_rule(self):
        # stima-api#12453, 2026-12-17 live: `mac-card #2378`, working, tempo idle, tasks 0 queued 0, transcript 361 min,
        # no child process, was `not-allowlisted`. Between turns a mac-card job is `done` and idle (it waits for CI or a
        # merge), so done, failed and a usage-limit block never stop one.
        self.idle_cfg()
        limit = "rate limited — wait and retry · You've hit your weekly limit · resets 2am"
        self.working("m0000001", 701, name="mac-card #2378", age_min=361)
        self.working("m0000002", 702, name="mac-card #2379", age_min=361, state="done")
        self.working("m0000003", 703, name="mac-card #2380", age_min=361, state="failed")
        self.working("m0000004", 704, name="mac-card #2381", age_min=361, state="blocked", needs=limit)
        self.working("m0000005", 705, name="mac-card #2382", age_min=361, child=True)
        self.working("m0000006", 706, name="mac-card #2383", age_min=10)
        self.working("m0000007", 707, name="fix the login page", age_min=361)  # neither list
        why = {s: reaper.bg_judge(s, self.workers[s], reaper.read_job(self.cfg, s), self.table, set(), self.cfg, NOW)
               for s in self.workers}
        self.assertEqual(why, {
            "m0000001": ("idle working 361 min, no child process, no transcript turn for 60 min", ""),
            "m0000002": ("", "idle-working-only:state done"), "m0000003": ("", "idle-working-only:state failed"),
            "m0000004": ("", "idle-working-only:state blocked"), "m0000005": ("", "working:child-process"),
            "m0000006": ("", "working:transcript-recent"), "m0000007": ("", "not-allowlisted")})
        found, _ = self.candidates()
        self.assertEqual([s for s, _, _ in found], ["m0000001"])
        claude = reaper.claude_bin()
        with mock.patch.object(reaper, "run", return_value=(0, "")) as run, \
             mock.patch.object(reaper, "ps_table", return_value=self.table), \
             mock.patch.object(reaper.time, "time", return_value=NOW):  # re-judged at stop time
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)  # BG_IDLE_WORKING=shadow
            self.assertEqual((n, run.call_count), (0, 0))
            self.assertTrue(notes[0].startswith("bg stop: would stop m0000001 mac-card #2378 (idle working 361 min"), notes)
            both = dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply")
            notes, n = reaper.stop_bg(both, NOW, True, reaper.bg_stop_candidates(both, NOW, self.table)[0])
        self.assertEqual(n, 1)
        self.assertEqual([c.args[0] for c in run.call_args_list], [[claude, "stop", "m0000001"]])

    def test_a_never_listed_name_is_kept_even_when_allowlisted(self):
        self.idle_cfg(BG_STOP_NAMES="*")
        self.working("f0000004", 604, name="release-owner #11")
        found, _ = self.candidates()
        self.assertEqual(found, [])
        self.assertEqual(reaper.bg_judge("f0000004", self.workers["f0000004"], reaper.read_job(self.cfg, "f0000004"),
                                         self.table, set(), self.cfg, NOW), ("", "protected"))

    def test_idle_working_off_or_a_bad_bound_stops_nothing(self):
        self.idle_cfg(BG_IDLE_WORKING="off")
        self.working("f0000001", 601)
        self.assertEqual(self.candidates()[0], [])
        for bad in ("soon", "nan", "inf", "0", "-5"):
            self.cfg = dict(self.cfg, BG_IDLE_WORKING="shadow", BG_IDLE_WORKING_MINUTES=bad)
            self.assertEqual(self.candidates()[0], [], bad)

    def test_the_idle_bound_is_the_conf_key(self):
        self.idle_cfg(BG_IDLE_WORKING_MINUTES="400")
        self.working("f0000001", 601, age_min=300)
        self.assertEqual(self.candidates()[0], [])

    def test_a_candidate_that_changed_since_the_read_is_not_stopped(self):
        found = [("b0", "loop #0", "state done"), ("b1", "loop #1", "state done")]
        again = {"b0": ([], {"b0": "loop #0"}), "b1": ([("b1", "loop #1", "state done")], {"b1": "loop #1"})}
        with mock.patch.object(reaper, "bg_stop_candidates", side_effect=lambda c, n, only=None, judged=None: again[only]), \
             mock.patch.object(reaper, "run", return_value=(0, "")) as run:
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)
        self.assertEqual(n, 1)
        self.assertEqual([c.args[0] for c in run.call_args_list], [[reaper.claude_bin(), "stop", "b1"]])
        self.assertEqual(notes[0], "bg stop: kept b0 loop #0 (no longer a candidate at stop time)")

    def test_shadow_lists_and_apply_stops_with_claude_stop_only_up_to_the_cap(self):
        found = [(f"b{i}", f"loop #{i}", "state done") for i in range(3)]
        rejudge = mock.patch.object(reaper, "bg_stop_candidates",
                                    side_effect=lambda c, n, only=None, judged=None: ([(only, "x", "state done")], {only: "x"}))
        with rejudge, mock.patch.object(reaper, "run", return_value=(0, "")) as run:
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="shadow"), NOW, True, found)
            self.assertEqual((n, run.call_count), (0, 0))
            self.assertEqual(notes[0], "bg stop: would stop b0 loop #0 (state done)")
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, False, found)  # a report-only run
            self.assertEqual((n, run.call_count), (0, 0))
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_STOP_MAX="2"), NOW, True, found)
        self.assertEqual(n, 2)
        claude = reaper.claude_bin()
        self.assertEqual([c.args[0] for c in run.call_args_list], [[claude, "stop", "b0"], [claude, "stop", "b1"]])
        self.assertEqual(notes[-1], "bg stop: deferred b2 loop #2 (per-round cap 2)")

    def test_claude_is_found_under_the_launchd_path(self):
        with mock.patch.dict(os.environ, {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}), \
             mock.patch.object(reaper.shutil, "which", return_value=None):
            self.assertEqual(reaper.claude_bin(), os.path.expanduser("~/.local/bin/claude"))
        with mock.patch.object(reaper.shutil, "which", return_value="/opt/x/claude"):
            self.assertEqual(reaper.claude_bin(), "/opt/x/claude")

    def test_a_failed_stop_names_its_exit_code(self):
        found = [("b0", "loop #0", "state done")]
        with mock.patch.object(reaper, "bg_stop_candidates", side_effect=lambda c, n, only=None, judged=None: (found, {})), \
             mock.patch.object(reaper, "run", return_value=(127, "")):
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)
        self.assertEqual((n, notes), (0, ["bg stop: could not stop b0 loop #0 (rc 127)"]))

    IDLE_WHY = reaper.BG_IDLE_PREFIX + "300 min, no child process, no transcript turn for 120 min"

    def test_a_listed_idle_working_candidate_takes_no_place_under_the_cap(self):
        found = [("b0", "loop #0", self.IDLE_WHY), ("b1", "loop #1", "state done"), ("b2", "loop #2", "state done")]
        rejudge = mock.patch.object(reaper, "bg_stop_candidates",
                                    side_effect=lambda c, n, only=None, judged=None: ([(only, "x", "state done")], {only: "x"}))
        with rejudge, mock.patch.object(reaper, "run", return_value=(0, "")) as run:
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_STOP_MAX="2"), NOW, True, found)
        claude = reaper.claude_bin()
        self.assertEqual([c.args[0] for c in run.call_args_list], [[claude, "stop", "b1"], [claude, "stop", "b2"]])
        self.assertEqual((n, notes[0]), (2, f"bg stop: would stop b0 loop #0 ({self.IDLE_WHY})"))

    def test_a_candidate_judged_idle_working_at_stop_time_is_kept_while_the_rule_is_in_shadow(self):
        found = [("b0", "loop #0", "state done")]
        rejudge = mock.patch.object(reaper, "bg_stop_candidates",
                                    side_effect=lambda c, n, only=None, judged=None: ([(only, "x", self.IDLE_WHY)], {only: "x"}))
        with rejudge, mock.patch.object(reaper, "run", return_value=(0, "")) as run:
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply"), NOW, True, found)
            self.assertEqual((n, run.call_count), (0, 0))
            self.assertIn("idle working at stop time", notes[0])
            counts = {}
            notes, n = reaper.stop_bg(dict(self.cfg, BG_STOP="apply", BG_IDLE_WORKING="apply"), NOW, True, found, counts)
        self.assertEqual((n, run.call_count, counts), (1, 1, {"idle": 1}))

    def test_idle_working_is_its_own_path_and_never_reads_as_an_acting_path_that_closed_nothing(self):
        bg = [("b0", "loop #0", self.IDLE_WHY), ("b1", "loop #1", "state done")]
        live = dict(self.cfg, BG_STOP="apply")
        rows = reaper.path_rows(live, True, [], [], 0, bg, 1)
        self.assertEqual((rows["BG_STOP"], rows["BG_IDLE_WORKING"]), (("apply", 1, 1), ("shadow", 1, 0)))
        rows = reaper.path_rows(live, True, [], [], 0, bg[:1], 0)
        self.assertEqual((rows["BG_STOP"], rows["BG_IDLE_WORKING"]), (("apply", 0, 0), ("shadow", 1, 0)))
        self.assertEqual(sum(c for m, c, _ in rows.values() if m == "apply"), 0)
        rows = reaper.path_rows(dict(live, BG_IDLE_WORKING="apply"), True, [], [], 0, bg, 2, 0, 1)
        self.assertEqual((rows["BG_STOP"], rows["BG_IDLE_WORKING"]), (("apply", 1, 1), ("apply", 1, 1)))
        rows = reaper.path_rows(dict(self.cfg, BG_STOP="shadow", BG_IDLE_WORKING="apply"), True, [], [], 0, bg, 0)
        self.assertEqual(rows["BG_IDLE_WORKING"], ("shadow", 1, 0))

    def test_idle_working_counts_its_own_shadow_rounds_and_only_a_pull_request_promotes_it(self):
        for group in (reaper.SHADOW_SOURCES, reaper.EXTERNAL_SOURCES, reaper.PR_ONLY_SOURCES):
            self.assertIn("BG_IDLE_WORKING", group)


class ActAtCloseTime(unittest.TestCase):
    """Review of 5d1ab45: the bare-tmux list is read before the sweep's later passes; a close re-reads it first."""

    def test_a_bare_tmux_candidate_that_changed_since_the_read_is_not_closed(self):
        found = [("old-a", "$1", 9.0), ("old-b", "$2", 9.0)]
        with mock.patch.object(reaper, "bare_tmux_sessions", return_value=[("old-b", "$2", 9.1)]), \
             mock.patch.object(reaper, "tmux", return_value=(0, "")) as tmux:
            notes = reaper.close_bare_tmux(dict(CFG, BARE_TMUX="apply"), NOW, True, found)
        self.assertEqual([c.args for c in tmux.call_args_list], [("kill-session", "-t", "$2")])
        self.assertEqual(notes[0], "bare tmux: kept old-a (no longer a candidate at close time)")
        with mock.patch.object(reaper, "bare_tmux_sessions", return_value=None), \
             mock.patch.object(reaper, "tmux", return_value=(0, "")) as tmux:
            reaper.close_bare_tmux(dict(CFG, BARE_TMUX="apply"), NOW, True, found)
        tmux.assert_not_called()  # tmux unreadable at close time: nothing closed

    def test_the_skipped_oracle_count_is_taken_under_its_lock(self):
        lock = mock.MagicMock()
        with mock.patch.object(reaper, "ORACLE_SKIPPED_LOCK", lock), mock.patch.object(reaper, "RUN_START", 0.0):
            self.assertEqual(reaper.oracle_timeout(dict(CFG, ORACLE_DEADLINE_SECONDS="1"), 60), 0)
        lock.__enter__.assert_called_once()


class CardReadBack(unittest.TestCase):
    """Review of 31112c1: claim_card_state() read a cc-reaper branch's number as a card that never exists, a merged
    pull request as unknown, and kept asking gh after a failed comment read (each ask up to 60 s, unbounded)."""

    SID = "0123abcd-0000-4000-8000-000000000000"
    CFG = dict(CFG, CHECKBY_REPO="theQuert/stima-api", DONE_GRACE="shadow")

    def setUp(self):
        for c in (reaper._issue_cache, reaper._issue_missing, reaper._issue_tried, reaper._comments_cache):
            c.clear()
            self.addCleanup(c.clear)
        reaper._issue_fallbacks[0] = 0
        self.graph = {}  # repo -> {number: state or None (no such issue)}
        self.comment_reads = []
        for name, value in (("issue_comments", REAL_ISSUE_COMMENTS), ("RUN_START", time.monotonic())):
            patcher = mock.patch.object(reaper, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_gh(self, cmd, timeout=30, cwd=None):
        if cmd[:3] == ["gh", "api", "graphql"]:
            repo = "/".join(a.split("=", 1)[1] for a in cmd if a.startswith(("o=", "n=")))
            got = self.graph.get(repo, {})
            nums = [m for m in got if f"i{m}:" in cmd[-1]]
            return 0, json.dumps({"data": {"repository": {f"i{n}": (None if got[n] is None else {"state": got[n]})
                                                          for n in nums}}})
        if cmd[:3] == ["gh", "issue", "view"] and "comments" in cmd:
            self.comment_reads.append(timeout)
            return 1, ""  # gh failing (rate limit, network)
        return 1, ""

    def card(self, repo, num):
        with mock.patch.object(reaper, "run", side_effect=self.run_gh):
            return reaper.claim_card_state(repo, num, self.SID, self.CFG)

    def test_a_number_missing_in_another_repo_is_the_checkby_repo_card_or_no_card(self):
        # branch_issue('claude/11279-reaper-done-close', cc-reaper) names theQuert/cc-reaper#11279, which is a 404.
        self.assertEqual(reaper.branch_issue("claude/11279-reaper-done-close", "theQuert/cc-reaper",
                                             "theQuert/stima-api"), ("theQuert/cc-reaper", "11279"))
        self.graph = {"theQuert/cc-reaper": {"11279": None, "40": None},
                      "theQuert/stima-api": {"11279": "CLOSED", "40": None}}
        self.assertEqual(self.card("theQuert/cc-reaper", "11279"), "closed")
        self.assertEqual(self.card("theQuert/cc-reaper", "40"), "none")  # missing in both: not a card
        reaper._issue_cache.clear(), reaper._issue_missing.clear(), reaper._issue_tried.clear()
        self.graph["theQuert/stima-api"]["11279"] = "OPEN"
        self.assertEqual(self.card("theQuert/cc-reaper", "11279"), "unknown")  # open there, comments unreadable
        self.graph = {"theQuert/stima-api": {"77": None}}
        self.assertEqual(self.card("theQuert/stima-api", "77"), "none")

    def test_a_merged_or_closed_pull_request_is_a_closed_card(self):
        self.graph = {"theQuert/cc-reaper": {"190": "MERGED", "191": "CLOSED", "192": "OPEN"}}
        self.assertEqual([self.card("theQuert/cc-reaper", n) for n in ("190", "191", "192")],
                         ["closed", "closed", "unknown"])

    def test_a_read_failure_is_unknown_not_missing(self):
        self.graph = {}  # the graphql call answers nothing for the number; the single fallback fails too
        self.assertEqual(self.card("theQuert/cc-reaper", "5"), "unknown")

    def session(self, idle_min, claims):
        return {"tmux": "w", "name": "w", "sid": self.SID, "status": "idle", "idle_min": idle_min, "bg_shells": [],
                "loop": False, "crons": 0, "scheduled": False, "asking": False, "kind": "interactive",
                "last_text": "SESSION-DONE: shipped", "text_at": time.time() - 3 * 3600, "prompt_at": 0,
                "claims": claims, "owned": []}

    def decide_and_alert(self, claims):
        with mock.patch.object(reaper, "run", side_effect=self.run_gh), \
             mock.patch.object(reaper, "oracle_brief", return_value=None), \
             mock.patch.object(reaper, "checkby_state", return_value="CLEAR"), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            keep = reaper.decide(self.session(90, claims), self.CFG)
            reaper.decide(self.session(30, claims), self.CFG)  # the DONE_GRACE trial asks again
            unknown = {}
            alive = reaper.done_alive([(self.session(90, claims), keep, "keep")], self.CFG, time.time(), unknown)
        return keep, alive, unknown

    def test_a_failed_comment_read_is_made_once_per_card_and_run(self):
        claims = [("theQuert/stima-api", "2"), ("theQuert/stima-api", "3")]
        self.graph = {"theQuert/stima-api": {"2": "OPEN", "3": "OPEN"}}
        keep, alive, unknown = self.decide_and_alert(claims)
        self.assertIn("card-unknown:#2", keep)
        self.assertIn("card-unknown:#3", keep)
        self.assertEqual(len(self.comment_reads), 2)  # was 7: 4 for the decide, 2 for the trial, 1 for done_alive
        self.assertTrue(all(0 < t <= 60 for t in self.comment_reads))
        self.assertEqual((alive, sorted(unknown)), ([], [f"{self.SID} theQuert/stima-api#2",
                                                         f"{self.SID} theQuert/stima-api#3"]))

    def test_no_comment_read_starts_past_the_oracle_deadline(self):
        self.graph = {"theQuert/stima-api": {"2": "OPEN"}}
        with mock.patch.object(reaper, "RUN_START", time.monotonic() - 10_000), \
             mock.patch.object(reaper, "run", side_effect=self.run_gh):
            self.assertEqual(reaper.claim_card_state("theQuert/stima-api", "2", self.SID, self.CFG), "unknown")
        self.assertEqual(self.comment_reads, [])

    def test_a_cross_repo_branch_number_that_is_no_card_does_not_hold_a_done_session(self):
        self.graph = {"theQuert/cc-reaper": {"40": None}, "theQuert/stima-api": {"40": None}}
        keep, alive, _ = self.decide_and_alert([("theQuert/cc-reaper", "40")])
        self.assertFalse([k for k in keep if k.startswith("card-")])
        self.assertEqual(len(alive), 1)

    def test_a_card_unknown_for_done_alert_hours_alerts(self):
        sdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sdir)
        self.graph = {"theQuert/stima-api": {"2": "OPEN"}}
        _, alive, unknown = self.decide_and_alert([("theQuert/stima-api", "2")])
        self.assertEqual(alive, [])
        lines, due = reaper.round_alerts(self.CFG, {}, alive, sdir, NOW, True, unknown)
        self.assertEqual((lines, due), ([], []))  # first seen unreadable: a transient gh failure is not paged
        lines, _ = reaper.round_alerts(self.CFG, {}, alive, sdir, NOW + 3600, True, unknown)
        self.assertEqual(lines, [])
        lines, due = reaper.round_alerts(self.CFG, {}, alive, sdir, NOW + 2 * 3600, True, unknown)
        self.assertEqual(len(due), 1)
        self.assertIn("card(s) unreadable over 2 h", due[0])
        self.assertIn("theQuert/stima-api#2", due[0])
        lines, _ = reaper.round_alerts(self.CFG, {}, alive, sdir, NOW + 3 * 3600, True, {})  # readable again
        lines, _ = reaper.round_alerts(self.CFG, {}, alive, sdir, NOW + 4 * 3600, True, unknown)
        self.assertEqual(lines, [])  # the clock starts over
        self.graph = {"theQuert/stima-api": {"2": "OPEN", "3": "OPEN"}}
        reaper._issue_cache.clear(), reaper._issue_tried.clear()
        cards = {"2": "unknown", "3": "open"}
        with mock.patch.object(reaper, "claim_card_state", side_effect=lambda r, n, sid, cfg: cards[n]):
            unknown = {}
            reaper.done_alive([(self.session(90, [("theQuert/stima-api", "2"), ("theQuert/stima-api", "3")]), [],
                                "keep")], self.CFG, time.time(), unknown)
        self.assertEqual(unknown, {})  # an open card is a reason to stay, not a fault


T0 = "Mon Dec 20 06:00:00 2026"
T1 = "Mon Dec 20 07:00:00 2026"


def row(ppid=1, start=T0, cmd="sleep 999"):
    return (ppid, start, cmd)


class Fake:
    """ps_table plus os.kill over a dict; TERM ends a pid unless it is in `ignores_term`."""

    def __init__(self, table, ignores_term=()):
        self.table, self.ignores_term, self.sent = dict(table), set(ignores_term), []

    def ps(self):
        return dict(self.table)

    def kill(self, pid, sig):
        self.sent.append((pid, sig))
        if pid in self.table and not (sig == signal.SIGTERM and pid in self.ignores_term):
            del self.table[pid]


def run_end(fake, snapshot, cfg=None):
    with mock.patch.object(reaper, "ps_table", fake.ps), mock.patch.object(reaper.os, "kill", fake.kill):
        return reaper.end_children(snapshot, cfg or {}, sleep=lambda _s: None)


class EndChildren(unittest.TestCase):
    def test_sleeper_ended_self_ended_not_counted(self):
        fake = Fake({200: row()})  # 100 ended by itself: absent from the table
        n = run_end(fake, [(100, T0), (200, T0)])
        self.assertEqual(n, 1)
        self.assertEqual(fake.sent, [(200, signal.SIGTERM)])

    def test_kill_after_term_ignored(self):
        fake = Fake({200: row()}, ignores_term={200})
        n = run_end(fake, [(200, T0)])
        self.assertEqual(n, 1)
        self.assertEqual(fake.sent, [(200, signal.SIGTERM), (200, signal.SIGKILL)])

    def test_reused_pid_untouched(self):
        fake = Fake({200: row(start=T1)})
        self.assertEqual(run_end(fake, [(200, T0)]), 0)
        self.assertEqual(fake.sent, [])

    def test_never_kill_pid_untouched(self):
        fake = Fake({200: row()})
        with mock.patch.dict(reaper.os.environ):
            reaper.os.environ.pop("CC_NEVER_KILL_PIDS", None)
            self.assertEqual(run_end(fake, [(200, T0)], {"CC_NEVER_KILL_PIDS": "200"}), 0)
        self.assertEqual(fake.sent, [])

    def test_unreadable_table_ends_nothing(self):
        fake = Fake({200: row()})
        with mock.patch.object(reaper, "ps_table", side_effect=reaper.subprocess.TimeoutExpired("ps", 1)), \
                mock.patch.object(reaper.os, "kill", fake.kill):
            with self.assertRaises(reaper.subprocess.TimeoutExpired):
                reaper.end_children([(200, T0)], {}, sleep=lambda _s: None)
        self.assertEqual(fake.sent, [])


class ReportRow(unittest.TestCase):
    def test_report_only_counts(self):
        self.assertEqual(reaper.children_note(3, apply=False), "would-reap children=3")

    def test_close_row_names_count(self):
        self.assertEqual(reaper.children_note(1, apply=True), " children-ended=1")



if __name__ == "__main__":
    unittest.main()
