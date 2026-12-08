#!/usr/bin/env python3
"""stima-api#11279, repair round: why the shadow paths never promoted themselves, and what kept the sweep past its budget.

Three root causes, one group of tests each (every test here fails on c01b0a1, the commit that installed the counters):

1. Streak. shadow_rounds() counted a round only when the previous round had a candidate (`elif prev`), so a path with
   no candidates (DONE_GRACE, STATE_DONE) never counted, and main() called it only for a sweep that finished
   (`swept and state_on`), so one aborted sweep stopped every path, BG_STOP and BARE_TMUX included, which read
   nothing the sweep reads. A round now counts for a path that was evaluated without error, candidates or not, and a
   path that was not evaluated keeps its streak and its last snapshot untouched.
2. Slow sweep. transcript_facts() read every live transcript (3.5 GB over 38 sessions on 2026-12-02) from byte 0 each
   round, with no deadline, and release_dead_claims() ran its serial `gh` calls past RUN_BUDGET. The scan is now
   incremental (a per-file cache of what the scan found, the offset it read to), cut at a deadline with its progress
   kept, gather() stops starting sessions past GATHER_BUDGET, and the dead-claim pass stops at RUN_BUDGET.
3. Stale sessions.json. It is written after gather(); a gather that outlasted the run meant no write for more than
   session_state.MAX_AGE_SECONDS, so the dead-claim pass found it stale. Cause 2 is its cause: the tests there are the
   gather and budget ones, and a gather cut by its budget still reaches the write.

Run: python3 tests/test_session_reaper_promotion.py"""

import gc
import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_session_state import CFG, NOW, reaper, session, ss  # noqa: E402  (the same loaded modules the Main tests patch)

import test_session_state as tss  # noqa: E402


def setUpModule():
    tss.setUpModule()


def tearDownModule():
    tss.tearDownModule()


def cand(name="t", status_at=1, idle=90):
    return {"name": name, "status_at": status_at, "active_at": status_at, "idle_min": idle}


class Counting(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text("APPLY=1\nSTATE_DONE=shadow\nORACLE_NOT_MINE=shadow\nDONE_GRACE=shadow\n"
                             "BARE_TMUX=shadow\nBG_STOP=shadow\n")
        self.sdir = self.tmp / "state"
        self.sdir.mkdir()
        patcher = mock.patch.object(reaper, "CONFIG", self.live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, i, sids=(), external=None, gaps=None, source="state_shadow"):
        seen = []
        for sid in sids:
            s = {"sid": sid, "tmux": f"t-{sid}", "status": "idle", "idle_min": 90, "status_at": 1}
            s.update({"state_shadow": "STATE_DONE"} if source == "state_shadow" else {source: True})
            seen.append((s, ["claim-unknown"], "would-close"))
        return reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.sdir, NOW + i * 1800,
                                    False, external, gaps)

    def counter(self):
        return json.loads(reaper.rounds_path(self.sdir, self.live).read_text())

    def test_a_round_with_no_candidate_counts_clean_but_verifies_nothing(self):
        for i, sids in enumerate([("a0",), ("a1",), ("a2",), (), (), ()]):
            self.sweep(i, sids)
        data = self.counter()["STATE_DONE"]
        self.assertEqual((data["streak"], data["verified"], data["sessions"]), (5, 3, ["a0", "a1", "a2"]))
        self.assertEqual(reaper.load_config(self.live)["STATE_DONE"], "shadow")

    def test_enough_verified_rounds_promote_and_empty_rounds_between_them_do_not_reset(self):
        for i, sids in enumerate([("a0",), ("a1",), ("a2",), (), ("a0",), ("a1",), ()]):
            self.sweep(i, sids)
        self.assertEqual(self.counter()["STATE_DONE"]["verified"], 5)
        self.assertEqual(reaper.load_config(self.live)["STATE_DONE"], "apply")

    def test_the_not_mine_path_counts_its_rounds_but_never_promotes_itself(self):
        # stima-api#12383: a not-mine candidate is meant to stay idle until its check-by, so "still idle next round"
        # verifies nothing about its close; STATE_DONE on the same streak promotes as before
        lines = []
        for i, sids in enumerate([("a0",), ("a1",), ("a2",), (), ("a0",), ("a1",), ()]):
            seen = [({"sid": sid, "tmux": f"t-{sid}", "status": "idle", "idle_min": 90, "status_at": 1,
                      "state_shadow": "STATE_DONE", "oracle_not_mine_shadow": {"1": "x"}}, ["claim-unknown"], "would-close")
                    for sid in sids]
            lines = reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.sdir, NOW + i * 1800)
        data = self.counter()["ORACLE_NOT_MINE"]
        self.assertEqual((data["verified"], len(data["sessions"])), (5, 3))
        cfg = reaper.load_config(self.live)
        self.assertEqual((cfg["ORACLE_NOT_MINE"], cfg["STATE_DONE"]), ("shadow", "apply"))
        self.assertNotIn("ORACLE_NOT_MINE=apply", self.live.read_text())
        self.assertTrue(any(ln.startswith("- ORACLE_NOT_MINE=shadow:") and "pull request" in ln for ln in lines))

    def test_empty_rounds_then_one_verified_round_do_not_promote(self):
        for i, sids in enumerate([(), (), (), (), (), ("a0", "a1", "a2"), ()]):
            self.sweep(i, sids)
        data = self.counter()["STATE_DONE"]
        self.assertEqual((data["streak"], data["verified"], data["sessions"]), (6, 1, ["a0", "a1", "a2"]))
        self.assertEqual(reaper.load_config(self.live)["STATE_DONE"], "shadow")

    def test_the_first_round_has_nothing_to_verify_and_counts_nothing(self):
        self.sweep(0, ())
        self.assertEqual(self.counter()["STATE_DONE"].get("streak", 0), 0)

    def test_quiet_rounds_alone_never_flip_a_path(self):
        for i in range(12):
            self.sweep(i, ())
        data = self.counter()["STATE_DONE"]
        self.assertGreaterEqual(data["streak"], 5)
        self.assertEqual(data.get("sessions", []), [])  # nothing was ever verified: the 3-session rule holds it
        self.assertEqual(reaper.load_config(self.live)["STATE_DONE"], "shadow")
        self.assertNotIn("STATE_DONE=apply", self.live.read_text())

    def test_a_path_that_was_not_evaluated_keeps_its_streak_and_its_snapshot(self):
        for i in range(4):
            self.sweep(i, (f"a{i % 3}",))
        before = self.counter()["STATE_DONE"]
        self.assertEqual(before["streak"], 3)
        lines = self.sweep(4, (), gaps={"STATE_DONE": "the sweep aborted"})
        self.assertIn("- STATE_DONE=shadow: no round counted: not evaluated this round (the sweep aborted)", lines)
        after = self.counter()["STATE_DONE"]
        self.assertEqual((after["streak"], after["sessions"], after["last"]),
                         (before["streak"], before["sessions"], before["last"]))
        self.sweep(5, ("a1",))  # the next evaluated round judges the old snapshot
        self.assertEqual(self.counter()["STATE_DONE"]["streak"], 4)

    def test_a_round_nothing_counted_in_leaves_the_round_clock_alone(self):
        self.sweep(0, ("a0",))
        before = self.counter()["_last_round_at"]
        gaps = {c: "the sweep aborted" for c in reaper.SHADOW_SOURCES if c not in reaper.EXTERNAL_SOURCES}
        self.sweep(1, (), external={"BARE_TMUX": (None, None), "BG_STOP": (None, None)}, gaps=gaps)
        self.assertEqual(self.counter()["_last_round_at"], before)

    def test_an_abort_does_not_stop_the_paths_that_read_nothing_the_sweep_reads(self):
        gaps = {c: "the sweep aborted" for c in reaper.SHADOW_SOURCES if c not in reaper.EXTERNAL_SOURCES}
        for i in range(6):
            b = {"b0": "loop #1", "b1": "loop #2", "b2": "loop #3"}
            self.sweep(i, (), external={"BARE_TMUX": ({}, set()), "BG_STOP": (b, set(b))}, gaps=gaps)
        cfg = reaper.load_config(self.live)
        self.assertEqual((cfg["BG_STOP"], cfg["STATE_DONE"], cfg["DONE_GRACE"]), ("apply", "shadow", "shadow"))
        self.assertNotIn("streak", self.counter().get("STATE_DONE", {}))

    def test_a_miss_in_an_evaluated_path_still_resets_while_another_is_not_evaluated(self):
        for i in range(4):
            self.sweep(i, (f"a{i % 3}",))
        s = {"sid": "a0", "tmux": "t-a0", "status": "busy", "idle_min": 0, "status_at": 2, "state_shadow": "STATE_DONE"}
        reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), [(s, ["x"], "keep")], self.sdir,
                             NOW + 4 * 1800, False, None, {"DONE_GRACE": "the sweep aborted"})
        data = self.counter()
        self.assertEqual((data["STATE_DONE"]["streak"], len(data["STATE_DONE"]["misses"])), (0, 1))


class Gaps(unittest.TestCase):
    """evaluation_gaps(): which internal paths a finished or aborted sweep did not evaluate."""

    def setUp(self):
        for name, value in (("SKIPPED", []), ("STATE_ROWS", [])):
            p = mock.patch.object(reaper, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(reaper, "ORACLE_SKIPPED", [0])
        p.start()
        self.addCleanup(p.stop)
        self.ok = [(session(), [], "keep")]
        self.internal = {"STATE_DONE", "DONE_GRACE", "ORACLE_NOT_MINE", "DONE_RELEASE"}

    def gaps(self, swept=True, state_on=True, seen=None):
        return reaper.evaluation_gaps(swept, state_on, self.ok if seen is None else seen)

    def test_a_clean_finished_sweep_has_no_gap(self):
        self.assertEqual(self.gaps(), {})

    def test_an_aborted_sweep_or_a_missing_state_is_a_gap_for_every_internal_path(self):
        self.assertEqual(set(self.gaps(swept=False)), self.internal)
        self.assertEqual(set(self.gaps(state_on=False)), self.internal)
        self.assertIn("aborted", self.gaps(swept=False)["STATE_DONE"])

    def test_sessions_the_run_did_not_judge_are_a_gap(self):
        seen = self.ok + [(session(sid="b"), ["unjudged:run-budget"], "keep")]
        self.assertEqual(set(self.gaps(seen=seen)), self.internal)
        reaper.SKIPPED.append(("work tmux=w sid=abc12345 pid=1", "gather-budget", True))
        self.assertEqual(set(self.gaps()), self.internal)

    def test_a_skipped_oracle_read_an_unread_transcript_or_a_failed_decide_is_a_gap(self):
        reaper.ORACLE_SKIPPED[0] = 2
        self.assertEqual(set(self.gaps()), self.internal)
        reaper.ORACLE_SKIPPED[0] = 0
        self.assertEqual(set(self.gaps(seen=[(session(scan_unread=True), ["transcript-unread"], "keep")])), self.internal)
        self.assertEqual(set(self.gaps(seen=[(session(), [], "error")])), self.internal)

    def test_an_error_names_only_its_own_path(self):
        self.assertEqual(set(self.gaps(seen=[(session(done_grace_error="boom"), [], "keep")])), {"DONE_GRACE"})
        self.assertEqual(set(self.gaps(seen=[(session(oracle_not_mine_error="x"), [], "keep")])), {"ORACLE_NOT_MINE"})
        self.assertEqual(set(self.gaps(seen=[(session(state_error="x"), [], "keep")])), {"STATE_DONE"})

    def test_a_state_the_round_could_not_judge_is_a_gap_for_the_state_path_only(self):
        for reason in ("round-deadline", "judge-timeout", "error:ValueError: x", "brief-unread-in-this-run"):
            reaper.STATE_ROWS[:] = [{"state": "UNKNOWN", "reasons": [reason]}]
            self.assertEqual(set(self.gaps()), {"STATE_DONE"}, reason)
        reaper.STATE_ROWS[:] = [{"state": "UNKNOWN", "reasons": ["oracle-unknown:#1 unread"]}]
        self.assertEqual(self.gaps(), {})


class AbortedSweep(unittest.TestCase):
    """main(): a sweep that aborts counts the paths it did not touch and leaves the others where they were."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text(f"REPORT={self.tmp / 'report.md'}\nCC_NEVER_KILL_PIDS=\nDONE_INBOX=\n"
                             f"REAPED_DIR={self.tmp / 'reaped'}\nCLOSED_LOG={self.tmp / 'closed.md'}\n"
                             "DEAD_CLAIMS=off\nBARE_TMUX=off\nBG_STOP=shadow\nSTATE_DONE=shadow\nAPPLY=1\n")
        self.state = self.tmp / ".cc-reaper" / "state"
        self.state.mkdir(parents=True)
        self.counter = reaper.rounds_path(self.state, self.live)

    def run_main(self, gather_error):
        bg = [("b0", "loop #1", "state done"), ("b1", "loop #2", "state done"), ("b2", "loop #3", "state done")]
        patches = [mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "CONFIG", self.live),
                   mock.patch.object(reaper, "gather", side_effect=gather_error),
                   mock.patch.object(reaper, "reap", side_effect=AssertionError("a test run never reaps")),
                   mock.patch.object(reaper, "recover_exiting", return_value=[]),
                   mock.patch.object(reaper, "alert"), mock.patch.object(reaper, "oracle_claims", return_value=[]),
                   mock.patch.object(reaper, "bg_stop_candidates", return_value=(bg, {"b0": "x", "b1": "x", "b2": "x"})),
                   mock.patch.object(reaper, "stop_bg", return_value=([], 0)),
                   mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "", ss.ENV_FILE: str(self.tmp / "sessions.json")})]
        for p in patches:
            p.start()
        try:
            rc = reaper.main(["--config", str(self.live)])
        finally:
            for p in reversed(patches):
                p.stop()
        del patches, p
        gc.collect()
        return rc, (self.tmp / "report.md").read_text()

    def seed(self):
        b = {"b0": {"name": "loop #1"}, "b1": {"name": "loop #2"}, "b2": {"name": "loop #3"}}
        self.counter.write_text(json.dumps({
            "_last_round_at": 1.0,
            "BG_STOP": {"last": b, "streak": 4, "verified": 4, "sessions": ["b0", "b1", "b2"]},
            "STATE_DONE": {"last": {"s1": {"name": "t", "status_at": 1, "active_at": 1, "idle_min": 90}},
                           "streak": 3, "verified": 3, "sessions": ["s1", "s2", "s3"]}}))

    def test_the_fifth_clean_background_round_promotes_though_the_sweep_aborted(self):
        self.seed()
        rc, report = self.run_main(TimeoutError("run passed RUN_BUDGET+300 (1500 s); remaining sessions unjudged"))
        self.assertIn("sweep aborted: TimeoutError", report)
        self.assertIn("- FLIP: BG_STOP=apply written to", report)
        self.assertIn("BG_STOP=apply", self.live.read_text())
        self.assertNotIn("STATE_DONE=apply", self.live.read_text())

    def test_the_paths_the_aborted_sweep_did_not_evaluate_keep_their_progress(self):
        self.seed()
        self.run_main(TimeoutError("run passed RUN_BUDGET+300"))
        data = json.loads(self.counter.read_text())
        self.assertEqual((data["STATE_DONE"]["streak"], data["STATE_DONE"]["sessions"]), (3, ["s1", "s2", "s3"]))
        self.assertEqual(list(data["STATE_DONE"]["last"]), ["s1"])


# ---- the transcript scan ----

def line(t, *blocks_):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
    return json.dumps({"type": "assistant", "timestamp": stamp, "message": {"content": list(blocks_)}}) + "\n"


def wakeup(t, delay=600, stop=False):
    return line(t, {"type": "tool_use", "name": "ScheduleWakeup", "input": {"delaySeconds": delay, "stop": stop}})


def cron(t, expr="*/5 * * * *", recurring=True):
    return line(t, {"type": "tool_use", "name": "CronCreate", "input": {"cron": expr, "recurring": recurring}})


def uncron(t):
    return line(t, {"type": "tool_use", "name": "CronDelete", "input": {"id": "x"}})


def text(t, words="working"):
    return line(t, {"type": "text", "text": words})


FACTS = ("loop", "crons", "last_text", "text_at", "asking", "prompt_at", "activity_at", "sysinput_at")


class Scan(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = self.tmp / "t.jsonl"
        self.cache = {}

    def append(self, *lines):
        with open(self.path, "ab") as f:
            f.write("".join(lines).encode())

    def facts(self, cache=True, **kw):
        return reaper.transcript_facts(self.path, NOW, cache=self.cache if cache else None, **kw)

    def same(self):
        got, want = self.facts(), self.facts(cache=False)
        self.assertEqual({k: got[k] for k in FACTS}, {k: want[k] for k in FACTS})
        return got

    def test_an_incremental_scan_finds_what_a_full_scan_finds_at_every_step(self):
        rng = random.Random(7)
        t = NOW - 40000
        for step in range(60):
            t += rng.randint(10, 900)
            self.append(*rng.choice([
                [wakeup(t, rng.choice([60, 600, 3000]), rng.random() < .2)],
                [cron(t, rng.choice(["*/5 * * * *", "0 3 1 1 *", "30 4 2 12 *"]), rng.random() < .5)],
                [uncron(t)], [text(t)], [text(t), wakeup(t + 1)], ['{"type": "user", "message": {"content": "hi"}}\n']]))
            self.same()
        self.assertGreater(self.cache[str(self.path)]["off"], 0)

    def test_a_scan_with_a_cache_reads_only_what_was_appended(self):
        self.append(*[text(NOW - 90000 + i) for i in range(2000)], wakeup(NOW - 100))
        size = self.path.stat().st_size
        read = []

        class Proxy:
            def __init__(self, f):
                self.f = f

            def __iter__(self):
                for ln in self.f:
                    read.append(len(ln))
                    yield ln

            def __getattr__(self, name):
                return getattr(self.f, name)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        real = open
        with mock.patch.object(reaper, "open", create=True, side_effect=lambda p, m="r", *a, **k: Proxy(real(p, m, *a, **k))):
            self.assertTrue(self.facts()["loop"])
            self.assertEqual(sum(read), size)  # the first scan is the whole file
            read.clear()
            self.append(text(NOW - 50), cron(NOW - 40))
            facts = self.facts()
        self.assertEqual(facts["crons"], 1)
        self.assertTrue(facts["loop"])
        self.assertLess(sum(read), 3000)  # only the two appended lines, not the 200 KB before them

    def test_a_scan_past_its_deadline_keeps_its_progress_and_says_it_is_unread(self):
        self.append(*[text(NOW - 90000 + i) for i in range(1000)], wakeup(NOW - 100))
        facts = self.facts(deadline=time.monotonic() - 1)
        self.assertTrue(facts["scan_unread"])
        part = self.cache[str(self.path)]["off"]
        self.assertTrue(0 < part < self.path.stat().st_size)
        done = self.facts()  # the next run finishes from there
        self.assertFalse(done["scan_unread"])
        self.assertTrue(done["loop"])
        self.assertEqual(self.cache[str(self.path)]["off"], self.path.stat().st_size)

    def test_a_replaced_or_rewritten_file_is_scanned_again(self):
        self.append(wakeup(NOW - 100), text(NOW - 90))
        self.assertTrue(self.facts()["loop"])
        new = self.tmp / "new.jsonl"  # another inode, longer
        new.write_text(text(NOW - 90) * 5 + text(NOW - 80))
        os.replace(new, self.path)
        self.assertFalse(self.facts()["loop"])
        self.same()
        self.path.write_text(wakeup(NOW - 100) + text(NOW - 90) * 20)  # same inode, rewritten from the start
        self.assertTrue(self.same()["loop"])
        self.path.write_text(text(NOW - 90))  # shorter than the cached offset
        self.assertFalse(self.same()["loop"])

    def test_another_file_with_the_same_bytes_before_the_offset_is_still_another_file(self):
        filler = text(NOW - 90) * 3  # what the cache's tail check compares: identical in both files
        wake = wakeup(NOW - 100)
        junk = '{"j":"' + "a" * (len(wake) - 9) + '"}\n'
        self.assertEqual(len(junk), len(wake))
        self.path.write_text(junk + filler)
        self.assertFalse(self.facts()["loop"])
        other = self.tmp / "other.jsonl"  # a different inode whose bytes before the cached offset end the same way
        other.write_text(wake + filler + text(NOW - 80))
        os.replace(other, self.path)
        self.assertTrue(self.same()["loop"])

    def test_a_line_still_being_written_counts_as_before_and_is_read_again_whole(self):
        self.append(text(NOW - 90))
        partial = wakeup(NOW - 100)
        with open(self.path, "ab") as f:
            f.write(partial.encode().rstrip(b"\n"))  # a complete record whose newline is not there yet
        got = self.same()
        self.assertTrue(got["loop"])
        self.assertLess(self.cache[str(self.path)]["off"], self.path.stat().st_size)  # not kept past the last newline
        self.append("\n", text(NOW - 50))
        self.assertTrue(self.same()["loop"])

    def test_a_stopped_wakeup_and_the_two_minute_grace_read_the_same_cached_or_not(self):
        for with_cache in (False, True):
            for lines, want in (([wakeup(NOW - 10, 600)], True),
                                ([wakeup(NOW - 10, 600), wakeup(NOW - 5, 600, stop=True)], False),  # the stop that follows
                                ([wakeup(NOW - 700, 600 + 60)], True),  # due 40 s ago: inside the grace
                                ([wakeup(NOW - 700, 500)], False),  # due 200 s ago
                                ([wakeup(NOW - 700, 500), wakeup(NOW - 10, 600)], True)):  # the newest wins
                self.cache.clear()
                self.path.write_text("".join(lines))
                self.assertEqual(self.facts(cache=with_cache)["loop"], want, (with_cache, lines))

    def test_the_cache_file_round_trips_and_a_bad_one_is_ignored(self):
        self.append(wakeup(NOW - 100), cron(NOW - 100))
        self.facts()
        store = self.tmp / "scan.json"
        reaper.save_scan_cache(store, self.cache, NOW)
        self.assertEqual(reaper.load_scan_cache(store), self.cache)
        store.write_text("{not json")
        self.assertEqual(reaper.load_scan_cache(store), {})
        store.write_text(json.dumps({"v": 99, "files": {"x": {}}}))
        self.assertEqual(reaper.load_scan_cache(store), {})
        reaper.save_scan_cache(store, {"gone": dict(self.cache[str(self.path)], seen=NOW - 9 * 86400)}, NOW)
        self.assertEqual(reaper.load_scan_cache(store), {})  # an entry unused for days is dropped


class Gather(unittest.TestCase):
    def gather(self, cfg=None, **patch):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        for pid, name in ((11, "one"), (12, "two")):
            (tmp / "sessions" / f"{pid}.json").write_text(json.dumps(
                {"kind": "interactive", "pid": pid, "procStart": "A", "sessionId": f"sid-{pid}", "tmux": f"{name}:0.%{pid}",
                 "status": "idle", "statusUpdatedAt": (NOW - 5400) * 1000, "cwd": "/w/a", "name": name}))
        transcript = tmp / "t.jsonl"
        transcript.write_text(text(NOW - 5000))
        state = dict(session="one", session_id="$1", pane_pid=10, cx=2, cy=0, alone=True, screen="❯ ")
        returns = {"ps_table": {10: (1, "P", "-zsh"), 11: (10, "A", "claude"), 12: (10, "A", "claude")},
                   "worktrees": [], "gh_repo": "theQuert/stima-api", "pane_state": state, "foreground": True,
                   "vim_mode": False, "subagent_activity": 0, "transcript_path": transcript, "attached_pane": None}
        with mock.patch.multiple(reaper, SESSIONS_DIR=tmp / "sessions"), \
             mock.patch.multiple(reaper, **{k: mock.Mock(return_value=v) for k, v in returns.items()}), \
             mock.patch.object(reaper, "GATHER_BUDGET", patch.get("budget", 300)):
            return reaper.gather(dict(CFG, **(cfg or {})), NOW), list(reaper.SKIPPED), tmp

    def test_a_gather_past_its_budget_starts_no_more_sessions_and_lists_them_unjudged(self):
        found, skipped, _ = self.gather(budget=-1)
        self.assertEqual(found, [])
        self.assertEqual(sorted(why for _, why, live in skipped if live), ["gather-budget", "gather-budget"])

    def test_sessions_json_lists_a_gather_budget_skip_as_unknown_with_its_sid_and_tmux_name(self):
        self.gather(budget=-1)
        sdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sdir)
        out = sdir / "sessions.json"
        with mock.patch.object(reaper, "state_file", return_value=out):
            reaper.produce_state(dict(CFG), [], NOW, sdir, live=True)
        rows = {r["sid"]: r for r in json.loads(out.read_text())["sessions"]}
        self.assertEqual(sorted(rows), ["sid-11", "sid-12"])
        self.assertEqual((rows["sid-11"]["tmux"], rows["sid-11"]["state"], rows["sid-11"]["idle_min"]),
                         ("one", "UNKNOWN", None))

    def test_gather_keeps_the_scan_cache_it_was_given(self):
        store = Path(tempfile.mkdtemp()) / "scan.json"
        self.addCleanup(shutil.rmtree, store.parent)
        found, _, tmp = self.gather(cfg={"_scan_cache": str(store)})
        self.assertEqual(len(found), 2)
        self.assertIn(str(tmp / "t.jsonl"), json.loads(store.read_text())["files"])
        self.assertFalse(found[0]["scan_unread"])


class UnreadState(unittest.TestCase):
    """A transcript not read to its end may hold a pending wakeup or cron: its session is working, never DONE."""

    def test_the_state_of_a_session_with_an_unread_transcript_is_working(self):
        with mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_claims", return_value=[]):
            done = ss.judge(session(), reaper, dict(CFG), NOW)
            unread = ss.judge(session(scan_unread=True), reaper, dict(CFG), NOW)
        self.assertEqual(done["state"], "DONE")
        self.assertEqual((unread["state"], unread["reasons"]), ("WORKING", ["transcript-unread"]))

    def test_decide_keeps_a_session_whose_transcript_was_not_read_to_its_end(self):
        s = session(scan_unread=True, last_text="done\n\nSESSION-DONE: nothing left")
        with mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "held_checkbys", return_value=[]), \
             mock.patch.object(reaper, "run", side_effect=AssertionError("a test never reaches GitHub")):
            keep = reaper.decide(s, dict(CFG), NOW)
        self.assertIn("transcript-unread", keep)


class RunBudget(unittest.TestCase):
    """The dead-claim pass reads GitHub serially; at load it spent the run (two of five timed-out rounds sat in it)."""

    def test_no_search_page_starts_past_the_run_budget(self):
        with mock.patch.object(reaper, "run", return_value=(0, "{}")) as run, mock.patch.object(reaper, "RUN_BUDGET", -1):
            self.assertIsNone(reaper.search_claimed("theQuert/stima-api"))
        run.assert_not_called()

    def test_a_search_page_is_cut_to_what_is_left_of_the_run(self):
        left = reaper.time.monotonic() - reaper.RUN_START + 40
        with mock.patch.object(reaper, "run", return_value=(1, "")) as run, mock.patch.object(reaper, "RUN_BUDGET", left):
            reaper.search_claimed("theQuert/stima-api")
        self.assertLessEqual(run.call_args.args[1], 41)

    def test_no_comment_batch_starts_past_the_run_budget_and_a_started_one_is_cut_to_what_is_left(self):
        with mock.patch.object(reaper, "run", return_value=(1, "")) as run, mock.patch.object(reaper, "RUN_BUDGET", -1):
            self.assertEqual(reaper.read_comment_batches("theQuert/stima-api", [1, 2]), {})
        run.assert_not_called()
        left = reaper.time.monotonic() - reaper.RUN_START + 40  # 40 s of the run left
        with mock.patch.object(reaper, "run", return_value=(1, "")) as run, mock.patch.object(reaper, "RUN_BUDGET", left):
            reaper.read_comment_batches("theQuert/stima-api", [1])
        self.assertLessEqual(run.call_args.args[1] if len(run.call_args.args) > 1 else run.call_args.kwargs["timeout"], 41)

    def test_the_pass_reads_nothing_once_the_gather_was_cut(self):
        cfg = dict(reaper.DEFAULTS, DEAD_CLAIMS="apply")
        with mock.patch.object(reaper, "read_tmux_names", return_value={"x"}), \
             mock.patch.object(reaper, "read_state_live", return_value=({"x"}, set())), \
             mock.patch.object(reaper, "SKIPPED", [("x sid=abc12345", "gather-budget", True)]), \
             mock.patch.object(reaper, "search_claimed", side_effect=AssertionError("must not read")):
            out = reaper.release_dead_claims(cfg, NOW, True)
        self.assertIn("gather", out["unreadable"])


if __name__ == "__main__":
    unittest.main()
