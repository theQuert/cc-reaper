#!/usr/bin/env python3
"""Isolated tests for the session reaper: every keep gate, transcript reading, the prompt
check, and a verifier calibrated against a real surviving process, tmux session and lock."""

from contextlib import ExitStack, redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "shell" / "session-reaper.py"
spec = importlib.util.spec_from_file_location("session_reaper", SOURCE)
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)
reaper.held_checkbys = lambda *a: []  # no GitHub search here; test_session_reaper_oracle_gate.py covers it
reaper.ROSTER = Path("/nonexistent/cc-reaper-test/roster.json")  # never the live daemon roster (stima-api#11279)
REAL_ISSUE_COMMENTS = reaper.issue_comments  # ClaimTime and BatchIssueState test the reader itself
reaper.issue_comments = lambda repo, num, cfg=None: []  # no GitHub read here; a test that needs comments patches it

CFG = dict(reaper.DEFAULTS, PROTECT="keep-* ci", IDLE_MINUTES="60", DISPATCH_FILE="")


def session(**kw):
    s = {"tmux": "work", "name": "work", "sid": "sid-1", "status": "idle", "idle_min": 90, "bg_shells": [],
         "loop": False, "crons": 0, "scheduled": False, "asking": False,
         "last_text": "SESSION-DONE: shipped the fix", "claims": [], "owned": []}
    s.update(kw)
    return s


class RunTimeout(unittest.TestCase):
    """cc-reaper#173: a timeout kills the whole process group."""

    def test_run_kills_a_grandchild_holding_the_pipe(self):
        t0 = time.monotonic()
        rc, out = reaper.run(["sh", "-c", "sleep 30 & wait"], timeout=1)
        self.assertEqual((rc, out), (1, ""))
        self.assertLess(time.monotonic() - t0, 10)


class Decide(unittest.TestCase):
    def keep(self, **kw):
        def brief(r, n, cfg, now):  # the oracle's view follows self.states: CLOSED ends, anything else is owed to sid-1
            st = self.states[n]
            if st == "UNKNOWN":
                return None
            if st == "CLOSED":
                return f"delivery #{n}: closed -> none"
            return (f"delivery #{n}: pr -> agent x\n  claimant: claude session sid-1; the step is that session's: hand it over")
        with mock.patch.object(reaper, "issue_state", side_effect=lambda r, n: self.states[n]), \
             mock.patch.object(reaper, "oracle_brief", side_effect=brief), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: w.get("problems", [])):
            return reaper.decide(session(**kw), CFG)

    def setUp(self):
        self.states = {"1": "CLOSED", "2": "OPEN"}

    def test_done_idle_clean_session_is_reaped(self):
        self.assertEqual(self.keep(), [])

    def test_each_gate_keeps_the_session(self):
        cases = {
            "protected": dict(tmux="keep-me"),
            "status:busy": dict(status="busy"),
            "status:shell": dict(status="shell"),
            "idle:30<60min": dict(idle_min=30),
            "shell-child": dict(bg_shells=[123]),
            "loop-pending": dict(loop=True),
            "scheduled-task": dict(crons=1),
            "waiting": dict(asking=True),
            "claim-unknown": dict(last_text="all good"),
            "issue-open:#2": dict(status="busy", last_text="", claims=[("o/r", "1"), ("o/r", "2")]),
            "owed-step:#2": dict(last_text="", claims=[("o/r", "1"), ("o/r", "2")]),
            "uncommitted:wt": dict(owned=[{"problems": ["uncommitted:wt"]}]),
            "not-foreground": dict(fg=False),
            "vim-mode": dict(vim=True),
        }
        for reason, kw in cases.items():
            with self.subTest(reason):
                self.assertIn(reason, self.keep(**kw))

    def test_scheduled_tasks_file_keeps_the_session(self):
        self.assertIn("scheduled-task", self.keep(scheduled=True))

    def test_session_file_name_is_also_matched_against_protection(self):
        self.assertIn("protected", self.keep(tmux="other", name="ci"))

    def test_closed_claims_count_as_done_without_a_done_line(self):
        self.assertEqual(self.keep(last_text="merged", claims=[("o/r", "1")]), [])

    def test_unknown_issue_state_keeps_the_session(self):
        self.states["1"] = "UNKNOWN"
        self.assertIn("issue-unknown:#1", self.keep(last_text="", claims=[("o/r", "1")]))

    def test_explicit_topic_end_phrases_count_as_done(self):
        for text in ("這個主題已經結束。", "This issue may be closed."):
            with self.subTest(text):
                self.assertEqual(self.keep(last_text=text), [])

    def test_a_request_for_authorization_is_waiting_even_when_done(self):
        text = "SESSION-DONE: staged\n\n等 production-authorization 才能上線。"
        self.assertIn("waiting", self.keep(last_text=text))

    def test_extra_waiting_patterns_come_from_the_config(self):
        text = "SESSION-DONE: drafted\n\nwaiting for Pat"
        self.assertEqual(self.keep(last_text=text), [])
        with mock.patch.dict(CFG, WAITING_EXTRA="waiting for Pat"):
            self.assertIn("waiting", self.keep(last_text=text))

    def test_the_done_line_itself_does_not_read_as_waiting(self):
        self.assertEqual(self.keep(last_text="SESSION-DONE: PR approved and merged"), [])


NOW0 = reaper.calendar.timegm((2026, 10, 27, 12, 0, 0, 0, 0, 0))
ENDED = "delivery #9: pr-open -> wait check-by  [d]\n  owner: stranded-step dispatcher wakes it; no watcher needed, and the session may end"
OTHER = "delivery #9: pr -> agent x\n  claimant: claude session other-sid (n); the step is that session's: hand it over while it lives"
MINE = OTHER.replace("other-sid", "sid-1")


class Routed(unittest.TestCase):
    def keep(self, routes, session_name="work"):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "dispatcher-routes.json"
            if routes is not None:
                f.write_text(routes if isinstance(routes, str) else json.dumps(routes))
            cfg = dict(CFG, DISPATCH_FILE=str(f))
            return reaper.decide(session(tmux=session_name), cfg, NOW0)

    def doc(self, **routes):
        return {"version": 1, "routes": {n: {"session": "work", "at": NOW0 - age, "reason": "x", "previous": ""}
                                         for n, age in routes.items()}}

    def test_a_young_route_keeps_an_otherwise_closable_session(self):
        self.assertEqual(self.keep(self.doc(**{"123": 600})), ["routed:#123"])

    def test_an_old_route_keeps_nothing(self):
        self.assertEqual(self.keep(self.doc(**{"123": 31 * 60})), [])

    def test_a_route_naming_another_session_keeps_nothing(self):
        self.assertEqual(self.keep(self.doc(**{"123": 60}), session_name="other"), [])

    def test_a_malformed_file_keeps_nothing(self):
        ok = {"session": "work", "at": NOW0 - 60}
        for bad in (None, "", "not json", "[]", "null", '{"routes": 5}', '{"routes": []}', '{"routes": {"1": 5}}',
                    json.dumps({"routes": {"1": {"session": "work", "at": "now"}}}),
                    json.dumps({"routes": {"1": {"session": "work", "at": None}}}),
                    json.dumps({"routes": {"1": {"session": 7, "at": NOW0 - 60}}}),
                    json.dumps({"routes": {"1": {"at": NOW0 - 60}}}),
                    json.dumps({"routes": {"1": {"session": "work", "at": True}}}),
                    '{"routes": {"1": {"session": "work", "at": 1' + "0" * 400 + "}}}",
                    '{"routes": {"1": {"session": "work", "at": NaN}}}',
                    '{"routes": {"1": {"session": "work", "at": Infinity}}}',
                    '{"routes": {"1": {"session": "work", "at": -Infinity}}}',
                    "[" * 200000):  # nested past the recursion limit
            with self.subTest(bad=bad):
                self.assertEqual(self.keep(bad), [])
        # one bad entry does not hide a good one beside it
        self.assertEqual(self.keep({"routes": {"1": 5, "2": ok}}), ["routed:#2"])

    def test_the_pass_start_read_does_not_raise_on_a_huge_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "r.json"
            f.write_text('{"routes": {"1": {"session": "work", "at": 1' + "0" * 400 + "}, "
                         '"2": {"session": "work", "at": %d}}}' % (NOW0 - 60))
            self.assertEqual(reaper.read_routes(dict(CFG, DISPATCH_FILE=str(f))), {"2": ("work", float(NOW0 - 60))})

    def test_a_route_written_after_the_pass_began_keeps_the_session_at_confirm_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "r.json"
            cfg = dict(CFG, DISPATCH_FILE=str(f), _routes={})  # the pass-start read saw nothing
            s = session()
            self.assertEqual(reaper.decide(s, cfg, NOW0), [])
            f.write_text(json.dumps({"routes": {"77": {"session": "work", "at": int(time.time()) - 5}}}))
            self.assertEqual(reaper.confirm_close(s, cfg, []), ["routed:#77"])

    def test_a_route_dated_in_the_future_is_ignored(self):
        self.assertEqual(self.keep(self.doc(**{"123": -600})), [])

    def test_the_newest_of_two_routes_is_reported(self):
        self.assertEqual(self.keep(self.doc(**{"5": 900, "9": 120, "7": 600})), ["routed:#9"])


class OracleClaims(unittest.TestCase):
    def keep(self, briefs, **kw):
        s = session(last_text="", claims=[("theQuert/stima-api", n) for n in briefs], **kw)
        s.setdefault("other_sids", ["other-sid"])
        with mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, now: briefs[n]), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            return reaper.decide(s, CFG, NOW0), s

    def test_all_ended_idle_has_no_issue_keep_reason(self):
        keep, s = self.keep({"1": ENDED, "2": OTHER, "3": "delivery #3: closed -> none"})
        self.assertEqual(keep, [])
        self.assertEqual(s["claim_marks"], ["#1:ended", "#2:ended", "#3:ended"])

    def test_owed_keeps_with_owed_step(self):
        keep, s = self.keep({"1": ENDED, "2": MINE})
        self.assertEqual(keep, ["owed-step:#2"])
        self.assertEqual(s["claim_marks"], ["#1:ended", "#2:owed"])

    def test_overdue_check_by_on_an_owed_claim_is_stalled(self):
        keep, s = self.keep({"2": MINE + "\n  check-by scheduled for 2026-10-27T10:00:00Z; the dispatcher wakes"})
        self.assertEqual(keep, ["owed-step:#2"])
        self.assertEqual(s["claim_marks"], ["#2:owed:stalled"])
        keep, s = self.keep({"2": MINE + "\n  check-by scheduled for 2026-10-27T18:00:00Z; the dispatcher wakes"})
        self.assertEqual(s["claim_marks"], ["#2:owed"])

    def test_unknown_is_kept(self):
        keep, s = self.keep({"1": ENDED, "2": None, "3": "garbled"})
        self.assertEqual(keep, ["issue-unknown:#2,#3"])

    def test_busy_session_keeps_the_old_issue_open(self):
        keep, s = self.keep({"1": ENDED}, status="busy")
        self.assertEqual(keep, ["status:busy", "issue-open:#1"])

    def test_protected_session_is_still_kept_when_all_ended(self):
        keep, s = self.keep({"1": ENDED}, tmux="keep-me")
        self.assertEqual(keep, ["protected"])

    def test_other_gates_still_apply_when_all_ended(self):
        keep, s = self.keep({"1": ENDED}, owned=[{"problems": ["unpushed:wt"]}], bg_shells=[1])
        self.assertEqual(keep, ["shell-child"])  # worktree_state is mocked empty: only the shell gate shows

    def test_report_row_shows_the_marks(self):
        keep, s = self.keep({"1": OTHER})
        s.update(pid=1, descendants=0)
        self.assertIn("#1:ended", reaper.report_line(s, keep, "would-reap"))


FIXTURES = json.loads((Path(__file__).resolve().parent / "fixtures" / "delivery-state-briefs.json").read_text())


def old_substring_classify(brief, sid, now):
    """The first version of classify_claim: the phrase anywhere in the brief ends the claim, any other claimant ends it."""
    m = reaper.BRIEF_STATE_RE.match(brief)
    if (m and m.group(1).lower() == "closed") or "the session may end" in brief:
        return "ended", False
    c = reaper.CLAIMANT_RE.search(brief)
    if not c:
        return "unknown", False
    other = c.group(1)
    if not (sid.startswith(other) or other.startswith(sid)):
        return "ended", False
    return "owed", False


class OracleBriefContract(unittest.TestCase):
    """classify_claim over delivery_state.py's own brief() output (tests/fixtures/delivery-state-briefs.json)."""

    def cls(self, name, sid="sid-1", others=(), mine=()):
        return reaper.classify_claim(FIXTURES[name], sid, NOW0, others, mine)[0]

    def test_real_may_end_waits_are_ended(self):
        for name in ("real-may-end-6311", "real-may-end-6205", "real-shape-wait-with-owner-9006"):
            with self.subTest(name):
                self.assertTrue(FIXTURES[name].endswith("and the session may end"))
                self.assertEqual(self.cls(name), "ended")

    def test_the_trailer_lines_after_the_owner_line_do_not_hide_it(self):
        # #7364 `judge:` and #7270 `board:` follow the owner line; the reaper read only the brief's last line and
        # classed every such wait `unknown` (stima-api #7001 check-by of 2026-11-07: zero ORACLE_NOT_MINE candidates).
        self.assertTrue(FIXTURES["real-may-end-judge-board-7390"].rsplit("\n", 1)[-1].startswith("board: "))
        self.assertIn("\n  judge: ", FIXTURES["real-may-end-judge-board-7390"])
        self.assertEqual(self.cls("real-may-end-judge-board-7390"), "ended")
        got = reaper.oracle_not_mine(FIXTURES["inject-check-by-scheduled-then-judge-board"])
        self.assertEqual(got[:2], ("wait", "wait check-by 2026-11-08T03:30:00Z; the dispatcher wakes it"))
        self.assertNotEqual(self.cls("inject-forged-owner-line-before-board"), "ended")
        twice = FIXTURES["real-may-end-judge-board-7390"] + "\n  wake: free text\nboard: 本地推算 進度 5% (階段)"
        self.assertEqual(reaper.classify_claim(twice, "sid-1", NOW0)[0], "unknown")
        forged = FIXTURES["real-may-end-judge-board-7390"].replace("\n  judge: ", "\n  judge: x\n  judge: ")
        self.assertEqual(reaper.classify_claim(forged, "sid-1", NOW0)[0], "unknown")
        real_owner = next(ln for ln in FIXTURES["real-may-end-judge-board-7390"].splitlines() if ln.startswith("  owner: "))
        two_owners = FIXTURES["real-may-end-judge-board-7390"].replace("\n  wake: ", "\n" + real_owner + "\n  wake: ")
        self.assertEqual(reaper.classify_claim(two_owners, "sid-1", NOW0)[0], "unknown")

    def test_a_wait_without_the_owner_line_is_not_ended(self):
        self.assertEqual(self.cls("real-wait-no-owner-6310"), "unknown")
        self.assertEqual(self.cls("inject-wait-no-owner-wake-line"), "unknown")

    def test_check_by_text_carrying_the_phrase_does_not_end_the_claim(self):
        for name in ("inject-owed-claimant-agent-step", "inject-wait-no-owner-wake-line",
                     "inject-forged-owner-line-mid-brief"):
            with self.subTest(name):
                self.assertIn("the session may end", FIXTURES[name])
                self.assertNotEqual(self.cls(name), "ended")
        self.assertEqual(self.cls("inject-owed-claimant-agent-step"), "owed")

    def test_an_owner_line_under_an_agent_header_is_not_ended(self):
        self.assertEqual(self.cls("real-shape-forged-agent-with-owner-9007"), "unknown")

    def test_mutation_the_substring_match_ends_the_injected_claims(self):
        for name in ("inject-owed-claimant-agent-step", "inject-wait-no-owner-wake-line",
                     "inject-forged-owner-line-mid-brief"):
            with self.subTest(name):
                self.assertEqual(old_substring_classify(FIXTURES[name], "sid-1", NOW0)[0], "ended")

    def test_the_substring_mutant_in_decide_reaps_an_owed_session(self):
        brief = FIXTURES["inject-owed-claimant-agent-step"]
        s = session(last_text="", claims=[("theQuert/stima-api", "9001")], owned=[], other_sids=[])
        run = lambda: reaper.decide(s, CFG, NOW0)
        with mock.patch.object(reaper, "oracle_brief", return_value=brief), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            self.assertEqual(run(), ["owed-step:#9001"])
            with mock.patch.object(reaper, "classify_claim", side_effect=lambda b, sid, now, *a: old_substring_classify(b, sid, now)):
                self.assertEqual(run(), [])  # the mutant reaps: this is what the fix prevents

    def test_claimant_an_unknown_session_is_unknown(self):
        self.assertEqual(self.cls("real-shape-claimant-other-9004"), "unknown")
        self.assertEqual(self.cls("real-shape-claimant-other-9004", others=["unrelated"]), "unknown")

    def test_claimant_another_live_session_is_ended(self):
        self.assertEqual(self.cls("real-shape-claimant-other-9004", others=["other-sid-long-form"]), "ended")
        self.assertEqual(self.cls("real-shape-claimant-other-9004", others=["other"]), "ended")

    def test_claimant_this_session_or_its_worktree_marker_is_owed(self):
        self.assertEqual(self.cls("real-shape-claimant-mine-9005"), "owed")
        # after /clear the sid is new, and the claim names the session that made the worktree
        self.assertEqual(self.cls("real-shape-claimant-other-9004", sid="new-sid", mine=["other-sid"]), "owed")
        # mine wins over a prefix collision with another live session
        self.assertEqual(self.cls("real-shape-claimant-other-9004", sid="new-sid", mine=["other-sid"], others=["other"]), "owed")

    def test_a_planning_brief_without_owner_or_claimant_is_unknown(self):
        self.assertEqual(self.cls("real-multiline-detail-6315"), "unknown")

    def test_oracle_is_asked_for_the_claim_repo_explicitly(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        reaper._brief_cache.clear()
        with mock.patch.object(reaper, "run", return_value=(0, FIXTURES["real-may-end-6311"])) as r:
            reaper.oracle_brief("theQuert/stima-api", "6311", dict(CFG, ORACLE_CACHE_DIR=d, ORACLE_ROOT=d), 1000)
        self.assertEqual(r.call_args.args[0][-2:], ["--repo", "theQuert/stima-api"])


class FreshState(unittest.TestCase):
    """Every test that touches the brief caches starts and ends with both empty, whatever ran before."""

    def setUp(self):
        reaper._brief_cache.clear()
        reaper._fresh_this_run.clear()
        self.addCleanup(reaper._brief_cache.clear)
        self.addCleanup(reaper._fresh_this_run.clear)


class OracleBrief(FreshState):
    def setUp(self):
        super().setUp()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.cfg = dict(CFG, ORACLE_CACHE_DIR=d, ORACLE_ROOT=d)
        reaper._brief_cache.clear()

    def test_second_call_uses_the_cache_then_expires(self):
        with mock.patch.object(reaper, "run", return_value=(0, ENDED)) as r:
            self.assertEqual(reaper.oracle_brief("theQuert/stima-api", "9", self.cfg, 1000), ENDED)
            reaper._brief_cache.clear()  # a later sweep is a new process: only the disk cache remains
            self.assertEqual(reaper.oracle_brief("theQuert/stima-api", "9", self.cfg, 1500), ENDED)
            self.assertEqual(r.call_count, 1)
            self.assertEqual(r.call_args.args[0][1:], ["scripts/ci/delivery_state.py", "9", "--brief", "--repo", "theQuert/stima-api"])
            reaper._brief_cache.clear()
            reaper.oracle_brief("theQuert/stima-api", "9", self.cfg, 1000 + 45 * 60 + 1)
            self.assertEqual(r.call_count, 2)

    def test_failure_is_none_and_not_cached(self):
        with mock.patch.object(reaper, "run", return_value=(1, "")) as r:
            self.assertIsNone(reaper.oracle_brief("theQuert/stima-api", "9", self.cfg, 1000))
            reaper._brief_cache.clear()
            self.assertIsNone(reaper.oracle_brief("theQuert/stima-api", "9", self.cfg, 1001))
            self.assertEqual(r.call_count, 2)

    def test_other_repo_is_not_asked(self):
        with mock.patch.object(reaper, "run", side_effect=AssertionError("ran")):
            self.assertIsNone(reaper.oracle_brief("theQuert/skills", "9", self.cfg, 1000))


class DoneCheckBy(unittest.TestCase):
    """The check-by-open keep gate (EL-FLOW-P2-2106) and the removed inbox DONE path (stima-api #7079)."""
    # 2026-10-25 22:00 TPE == 14:00 UTC
    NOW = reaper.calendar.timegm((2026, 10, 25, 14, 0, 0, 0, 0, 0))

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.inbox = Path(d) / "neo-inbox.md"
        self.cfg = dict(CFG, CHECKBY_REPO="o/r")
        self.checkby = "CLEAR"
        self.state, self.comments = "OPEN", []
        self.claim = reaper.calendar.timegm((2026, 10, 25, 10, 0, 0, 0, 0, 0))  # 18:00 TPE

    def keep(self, **kw):
        kw.setdefault("last_text", "all good")
        kw.setdefault("name", "ops-dispatch")
        kw.setdefault("claims", [("o/r", "2")])
        with mock.patch.object(reaper, "issue_state", side_effect=lambda r, n: self.state), \
             mock.patch.object(reaper, "issue_comments", side_effect=lambda r, n, cfg=None: self.comments), \
             mock.patch.object(reaper, "oracle_brief", return_value=None), \
             mock.patch.object(reaper, "checkby_state", side_effect=lambda r, n, c: self.checkby), \
             mock.patch.object(reaper, "claim_time", side_effect=lambda r, n, sid: self.claim), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            return reaper.decide(session(**kw), self.cfg, self.NOW)

    def test_an_inbox_done_header_closes_nothing_and_the_inbox_is_never_opened(self):
        """#7079: no neo-inbox read. A DONE header that used to reap the session is not looked at, even when the
        removed DONE_INBOX / DONE_INBOX_SHADOW settings still sit in a deployed config."""
        self.inbox.write_text("# inbox\n\nbody\n## K1 DONE · 2026-10-25 20:00 TPE · ops-dispatch\n\ntext\n")
        real_open = open

        def guarded(path, *a, **k):
            if "neo-inbox" in str(path):
                raise AssertionError(f"read the inbox {path}")
            return real_open(path, *a, **k)
        self.cfg = dict(self.cfg, DONE_INBOX=str(self.inbox), DONE_INBOX_SHADOW=str(self.inbox))
        with mock.patch("builtins.open", side_effect=guarded):
            self.assertEqual(self.keep(), ["issue-unknown:#2"])
        for gone in ("inbox_done", "inbox_done_header", "INBOX_HEADER_RE"):
            self.assertFalse(hasattr(reaper, gone), gone)
        for gone in ("DONE_INBOX", "DONE_INBOX_SHADOW"):
            self.assertNotIn(gone, reaper.DEFAULTS)

    SID = "0123abcd-0000-4000-8000-000000000000"
    CLAIMED = {"body": f"Claimed by claude session {SID[:8]} (work)\n\nworking on it"}
    RELEASED = {"body": f"Released by work session {SID} (reaped x); next: y\n\n<!-- session-reaper:{SID} -->"}

    def test_a_session_done_line_closes_a_claimed_session_only_once_its_card_reads_back_closed_or_released(self):
        # stima-api#11279, Leo: 「關前 REST 讀回卡 closed」. Check-by CLEAR, SESSION-DONE, the card still open: kept.
        done = dict(last_text="SESSION-DONE: shipped", sid=self.SID)
        self.assertEqual(self.keep(**done), ["card-open:#2"])
        self.comments = [self.CLAIMED, self.RELEASED]
        self.assertEqual(self.keep(**done), [])  # released by this session after its claim
        self.comments = [self.RELEASED, self.CLAIMED]
        self.assertEqual(self.keep(**done), ["card-open:#2"])  # claimed again after the release
        self.comments = [{"body": "Released by other session 99999999 (x)"}]
        self.assertEqual(self.keep(**done), ["card-open:#2"])  # someone else's release
        self.comments = None
        self.assertEqual(self.keep(**done), ["card-unknown:#2"])  # comments unreadable
        self.state, self.comments = "CLOSED", []
        self.assertEqual(self.keep(**done), [])
        self.state = "UNKNOWN"
        self.assertEqual(self.keep(**done), ["card-unknown:#2"])

    def test_open_check_by_keeps_a_session_done_line_session(self):
        self.checkby, self.state = "OPEN", "CLOSED"
        self.assertEqual(self.keep(last_text="SESSION-DONE: shipped"), ["check-by-open"])

    def test_gh_failure_keeps_check_by_unknown(self):
        self.checkby, self.state = "UNKNOWN", "CLOSED"
        self.assertEqual(self.keep(last_text="SESSION-DONE: shipped"), ["check-by-unknown"])

    def test_check_by_is_not_read_for_a_session_that_is_not_idle_long_enough(self):
        with mock.patch.object(reaper, "checkby_state", side_effect=AssertionError("fetched")), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            keep = reaper.decide(session(idle_min=10, claims=[("o/r", "2")]), self.cfg, self.NOW)
        self.assertEqual(keep, ["idle:10<60min"])


class CheckByState(unittest.TestCase):
    def state(self, out="", rc=0):
        reaper._checkby_cache.clear()
        with mock.patch.object(reaper, "run", return_value=(rc, out)) as r:
            st = reaper.checkby_state("theQuert/stima-api", "9", CFG)
        self.calls = r.call_args
        return st

    def test_asks_the_oracle_for_json(self):
        self.state(json.dumps({"pending_check_by": "", "due_check": ""}))
        cmd = self.calls.args[0]
        self.assertEqual(cmd[0], "python3")
        self.assertEqual(cmd[1:], [reaper.DEFAULTS["CHECKBY_ORACLE"], "9", "--json"])
        self.assertEqual(self.calls.kwargs["cwd"], "/Users/stimaclaw/GitHub/stima-api")

    def test_pending_or_due_is_open(self):
        self.assertEqual(self.state(json.dumps({"pending_check_by": "2026-10-26T06:00:00Z", "due_check": ""})), "OPEN")
        self.assertEqual(self.state(json.dumps({"pending_check_by": "", "due_check": "check-by x"})), "OPEN")

    def test_both_empty_is_clear(self):
        self.assertEqual(self.state(json.dumps({"pending_check_by": "", "due_check": "", "x": 1})), "CLEAR")

    def test_a_closed_issue_is_clear(self):
        payload = {"issue": 6090, "state": "closed", "stop": None,
                   "next": {"action": "none", "command": "", "detail": "closed as completed", "kind": "done"}}
        self.assertEqual(self.state(json.dumps(payload)), "CLEAR")

    def test_error_timeout_bad_json_or_missing_keys_is_unknown(self):
        self.assertEqual(self.state("{}", rc=1), "UNKNOWN")  # nonzero exit; run() also returns (1, "") on timeout
        self.assertEqual(self.state("not json"), "UNKNOWN")
        self.assertEqual(self.state(json.dumps({"pending_check_by": ""})), "UNKNOWN")
        self.assertEqual(self.state("[]"), "UNKNOWN")

    def test_a_claim_in_another_repo_is_unknown_without_asking(self):
        reaper._checkby_cache.clear()
        with mock.patch.object(reaper, "run", side_effect=AssertionError("asked")):
            self.assertEqual(reaper.checkby_state("theQuert/skills", "9", CFG), "UNKNOWN")

    def test_a_missing_oracle_file_is_unknown(self):
        reaper._checkby_cache.clear()
        cfg = dict(CFG, CHECKBY_ORACLE="/nonexistent/a/b/delivery_state.py")
        self.assertEqual(reaper.checkby_state("theQuert/stima-api", "9", cfg), "UNKNOWN")


class ClaimTime(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(reaper, "issue_comments", REAL_ISSUE_COMMENTS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_newest_claim_comment_for_the_session(self):
        reaper._claim_cache.clear()
        reaper._comments_cache.clear()
        out = json.dumps([
            {"body": "Claimed by x session abc", "createdAt": "2026-10-25T10:00:00Z"},
            {"body": "Claimed by x session abc", "createdAt": "2026-10-25T11:00:00Z"},
            {"body": "Claimed by y session zzz", "createdAt": "2026-10-25T13:00:00Z"}])
        with mock.patch.object(reaper, "run", return_value=(0, out)):
            self.assertEqual(reaper.claim_time("o/r", "9", "abc"),
                             reaper.calendar.timegm((2026, 10, 25, 11, 0, 0, 0, 0, 0)))
        reaper._claim_cache.clear()
        reaper._comments_cache.clear()
        with mock.patch.object(reaper, "run", return_value=(1, "")):
            self.assertIsNone(reaper.claim_time("o/r", "9", "abc"))


class BatchIssueState(unittest.TestCase):
    """One GraphQL call per repo answers every claimed issue (stima-api #6477); a failure falls back, bounded."""

    def setUp(self):
        for c in (reaper._issue_cache, reaper._issue_missing, reaper._issue_tried, reaper._comments_cache,
                  reaper._claim_cache):
            c.clear()
        reaper._issue_fallbacks[0] = 0
        patcher = mock.patch.object(reaper, "issue_comments", REAL_ISSUE_COMMENTS)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def answer(states):
        return json.dumps({"data": {"repository": {f"i{n}": (None if st is None else {"state": st})
                                                    for n, st in states.items()}}})

    def test_one_call_answers_open_closed_and_unknown_without_a_call_per_issue(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd)
            return 0, self.answer({"1": "CLOSED", "2": "OPEN", "3": None, "4": "MERGED"})
        with mock.patch.object(reaper, "run", side_effect=fake):
            reaper.batch_issue_states([("o/r", "1"), ("o/r", "2"), ("o/r", "3"), ("o/r", "4"), ("o/r", "2")])
            got = [reaper.issue_state("o/r", n) for n in "1234"]
        self.assertEqual(got, ["CLOSED", "OPEN", "UNKNOWN", "MERGED"])  # not CLOSED keeps the session
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["gh", "api", "graphql"])
        self.assertNotIn("issue", calls[0][1:2])

    def test_one_call_per_repo(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd)
            return 0, self.answer({"1": "OPEN"})
        with mock.patch.object(reaper, "run", side_effect=fake):
            reaper.batch_issue_states([("o/a", "1"), ("o/b", "1")])
        self.assertEqual(len(calls), 2)

    def test_numbers_beyond_the_chunk_size_take_another_call(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd)
            return 0, self.answer({str(n): "OPEN" for n in range(100, 100 + reaper.ISSUE_BATCH)})
        with mock.patch.object(reaper, "run", side_effect=fake):
            reaper.batch_issue_states([("o/r", str(n)) for n in range(100, 100 + reaper.ISSUE_BATCH + 1)])
        self.assertEqual(len(calls), 2)

    def test_a_failed_batch_falls_back_to_the_single_call_and_keeps_when_that_fails(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd[:3])
            return (0, "CLOSED\n") if cmd[1] == "issue" and cmd[3] == "1" else (1, "")
        with mock.patch.object(reaper, "run", side_effect=fake):
            reaper.batch_issue_states([("o/r", "1"), ("o/r", "2")])
            self.assertEqual(reaper.issue_state("o/r", "1"), "CLOSED")
            self.assertEqual(reaper.issue_state("o/r", "2"), "UNKNOWN")
        self.assertEqual(calls, [["gh", "api", "graphql"], ["gh", "issue", "view"], ["gh", "issue", "view"]])

    def test_an_answer_in_the_wrong_shape_is_a_failure_not_closed(self):
        for out in ("", "not json", json.dumps({"data": {"repository": None}}), json.dumps({"data": None}),
                    json.dumps({"errors": [{"type": "RATE_LIMITED"}]}), json.dumps({"data": {"repository": {"i1": {}}}})):
            reaper._issue_cache.clear()
            reaper._issue_tried.clear()
            reaper._issue_fallbacks[0] = 0
            with self.subTest(out=out), mock.patch.object(reaper, "run", return_value=(1, out)):
                reaper.batch_issue_states([("o/r", "1")])
                self.assertEqual(reaper.issue_state("o/r", "1"), "UNKNOWN")

    def test_the_fallback_is_bounded(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd[:3])
            return 1, ""
        with mock.patch.object(reaper, "run", side_effect=fake):
            for n in range(1, 21):
                self.assertEqual(reaper.issue_state("o/r", str(n)), "UNKNOWN")
        self.assertEqual(sum(c == ["gh", "issue", "view"] for c in calls), reaper.ISSUE_FALLBACKS)

    def test_an_unbatched_ask_makes_one_batch_call_not_a_view(self):
        with mock.patch.object(reaper, "run", return_value=(0, self.answer({"7": "CLOSED"}))) as r:
            self.assertEqual(reaper.issue_state("o/r", "7"), "CLOSED")
            self.assertEqual(reaper.issue_state("o/r", "7"), "CLOSED")
        self.assertEqual(r.call_count, 1)

    def test_a_repo_name_that_is_not_one_is_never_put_in_a_query(self):
        with mock.patch.object(reaper, "run", return_value=(1, "")) as r:
            reaper.batch_issue_states([('o/r") { x', "1"), ("o/r", "1; drop")])
        r.assert_not_called()

    def test_comments_are_read_once_per_issue_however_many_sessions_ask(self):
        out = json.dumps([{"body": "Claimed by x session aaa", "createdAt": "2026-10-25T10:00:00Z"},
                          {"body": "Claimed by x session bbb", "createdAt": "2026-10-25T11:00:00Z"}])
        with mock.patch.object(reaper, "run", return_value=(0, out)) as r:
            a, b = reaper.claim_time("o/r", "9", "aaa"), reaper.claim_time("o/r", "9", "bbb")
        self.assertEqual(r.call_count, 1)
        self.assertLess(a, b)

    def test_prefetch_asks_once_for_all_issues_and_decide_adds_no_issue_view(self):
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd[:3])
            return 0, self.answer({"1": "CLOSED", "2": "OPEN"})
        busy = [session(sid=f"s{i}", status="busy", last_text="", claims=[("o/r", "1"), ("o/r", "2")])
                for i in range(5)]
        with mock.patch.object(reaper, "run", side_effect=fake), \
             mock.patch.object(reaper, "oracle_brief", return_value=None), \
             mock.patch.object(reaper, "claim_time", return_value=None), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            reaper.prefetch(busy, CFG, time.time())
            keeps = [reaper.decide(s, CFG) for s in busy]
        self.assertEqual(calls, [["gh", "api", "graphql"]])
        self.assertTrue(all("issue-open:#2" in k for k in keeps))


class JudgeOrder(unittest.TestCase):
    def test_longest_idle_without_issues_first_busy_and_protected_last(self):
        sessions = [session(tmux="busy", name="busy", status="busy", idle_min=1, claims=[("o/r", "1")]),
                    session(tmux="keep-me", name="keep-me", idle_min=500),
                    session(tmux="issues", name="issues", idle_min=300, claims=[("o/r", "1"), ("o/r", "2")]),
                    session(tmux="young", name="young", idle_min=10),
                    session(tmux="old", name="old", idle_min=200),
                    session(tmux="oldest", name="oldest", idle_min=400),
                    session(tmux="one", name="one", idle_min=100, claims=[("o/r", "3")])]
        got = [s["tmux"] for s in sorted(sessions, key=lambda x: reaper.judge_order(x, CFG))]
        self.assertEqual(got, ["oldest", "old", "one", "issues", "young", "busy", "keep-me"])

    def test_a_budget_cut_leaves_candidates_unjudged_and_the_busy_ones_working(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=0\nREPORT={tmp / 'report.md'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\n")
        extra = dict(pid=5, start="S", file="f", status_at=1, cwd="/w", pane="%1", session_id="$1", descendants=0,
                     fg=True, sub_active=0, screen_tail="")
        sessions = [session(tmux="busy", name="busy", status="busy", idle_min=1, sid="b" * 10, **extra),
                    session(tmux="done", name="done", idle_min=300, sid="d" * 10, **extra),
                    session(tmux="late", name="late", idle_min=200, sid="l" * 10, **extra),
                    session(tmux="young", name="young", idle_min=20, sid="y" * 10, **extra)]
        judged = []

        def decide(s, cfg, now=None):
            judged.append(s["tmux"])
            reaper.RUN_BUDGET = -1  # the budget is spent after the first session
            return []
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "gather", return_value=sessions), \
             mock.patch.object(reaper, "prefetch"), mock.patch.object(reaper, "decide", side_effect=decide), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), mock.patch.object(reaper, "alert"), \
             mock.patch.object(reaper, "RUN_BUDGET", 1200.0):
            reaper.main(["--config", str(cfgfile)])
            reaper.RUN_BUDGET = 1200.0
        self.assertEqual(judged, ["done"])
        report = (tmp / "report.md").read_text()
        row = lambda name: [l for l in report.splitlines() if l.startswith(f"| {name} ")][0]  # noqa: E731
        # a candidate the budget cut off wanted a read; a busy or young session could not close, whatever the oracle says
        self.assertIn("unjudged:run-budget", row("late"))
        self.assertIn("working:status:busy", row("busy"))
        self.assertIn("working:idle:20<60min", row("young"))
        self.assertNotIn("unjudged", row("busy") + row("young"))


class Transcript(unittest.TestCase):
    def write(self, entries):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        p = Path(d) / "t.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        return p

    @staticmethod
    def assistant(*blocks, at="2026-10-11T00:00:00.000Z", side=False):
        return {"type": "assistant", "isSidechain": side, "timestamp": at,
                "message": {"content": list(blocks)}}

    @staticmethod
    def tool(name, **inp):
        return {"type": "tool_use", "name": name, "input": inp}

    NOW = reaper.calendar.timegm((2026, 10, 11, 0, 10, 0, 0, 0, 0))

    def test_only_a_future_unstopped_wakeup_is_a_pending_loop(self):
        future = self.write([self.assistant(self.tool("ScheduleWakeup", delaySeconds=1800))])
        fired = self.write([self.assistant(self.tool("ScheduleWakeup", delaySeconds=60))])
        stopped = self.write([self.assistant(self.tool("ScheduleWakeup", delaySeconds=1800)),
                              self.assistant(self.tool("ScheduleWakeup", stop=True))])
        self.assertTrue(reaper.transcript_facts(future, self.NOW)["loop"])
        self.assertFalse(reaper.transcript_facts(fired, self.NOW)["loop"])
        self.assertFalse(reaper.transcript_facts(stopped, self.NOW)["loop"])

    def test_a_cron_delete_cancels_only_the_cron_whose_id_it_names(self):
        def create(tid, job):
            return [self.assistant(dict(self.tool("CronCreate"), id=tid)),
                    {"type": "user", "timestamp": "2026-10-11T00:00:00.000Z", "message": {"content": [
                        {"type": "tool_result", "tool_use_id": tid,
                         "content": [{"type": "text", "text": f"Scheduled recurring job {job} (every 5 min)."}]}]}}]
        named = self.write(create("t1", "j1") + create("t2", "j2") + [self.assistant(self.tool("CronDelete", id="j1"))])
        self.assertEqual(reaper.transcript_facts(named, self.NOW)["crons"], 1)
        # a delete with no id, or of an id no create gave, cancels nothing (review of 5042292)
        unnamed = self.write([self.assistant(self.tool("CronCreate")), self.assistant(self.tool("CronCreate")),
                              self.assistant(self.tool("CronDelete")), self.assistant(self.tool("CronDelete", id="j9"))])
        self.assertEqual(reaper.transcript_facts(unnamed, self.NOW)["crons"], 2)

    def test_a_fired_one_shot_or_expired_recurring_cron_is_not_pending(self):
        def pinned(days):  # local-time cron fields for NOW + days
            t = time.localtime(self.NOW + days * 86400)
            return f"{t.tm_min} {t.tm_hour} {t.tm_mday} {t.tm_mon} *"
        fired = self.write([self.assistant(self.tool("CronCreate", cron=pinned(-0.5), recurring=False),
                                           at="2026-10-10T00:00:00.000Z")])
        future = self.write([self.assistant(self.tool("CronCreate", cron=pinned(1), recurring=False))])
        expired = self.write([self.assistant(self.tool("CronCreate", cron="*/5 * * * *"),
                                             at="2026-10-01T00:00:00.000Z")])
        fresh = self.write([self.assistant(self.tool("CronCreate", cron="*/5 * * * *"))])
        self.assertEqual(reaper.transcript_facts(fired, self.NOW)["crons"], 0)
        self.assertEqual(reaper.transcript_facts(future, self.NOW)["crons"], 1)
        self.assertEqual(reaper.transcript_facts(expired, self.NOW)["crons"], 0)
        self.assertEqual(reaper.transcript_facts(fresh, self.NOW)["crons"], 1)

    def test_last_text_and_pending_question_ignore_sidechains(self):
        p = self.write([
            self.assistant({"type": "text", "text": "SESSION-DONE: one"}),
            self.assistant(self.tool("AskUserQuestion")),
            self.assistant({"type": "text", "text": "subagent chatter"}, side=True),
        ])
        f = reaper.transcript_facts(p, self.NOW)
        self.assertEqual(f["last_text"], "SESSION-DONE: one")
        self.assertTrue(f["asking"])

    def test_an_answered_question_is_not_pending(self):
        p = self.write([self.assistant(self.tool("AskUserQuestion")),
                        self.assistant({"type": "text", "text": "thanks"})])
        self.assertFalse(reaper.transcript_facts(p, self.NOW)["asking"])


class Prompt(unittest.TestCase):
    SEP = "─" * 20

    def state(self, screen, cx=2, cy=1):
        return {"screen": screen, "cx": cx, "cy": cy}

    def test_empty_prompt_and_placeholder_qualify(self):
        self.assertTrue(reaper.empty_prompt(self.state(f"{self.SEP}\n❯ \n{self.SEP}")))
        self.assertTrue(reaper.empty_prompt(self.state(f"{self.SEP}\n❯ Try \"fix lint\"\n{self.SEP}")))

    def test_typed_text_is_read_through_the_no_break_space(self):
        self.assertEqual(reaper.cursor_line(self.state("x\n❯\xa0/exit  \ny")), "❯ /exit")

    def test_a_draft_a_dialog_or_the_exit_menu_disqualify(self):
        self.assertFalse(reaper.empty_prompt(self.state(f"{self.SEP}\n❯ hello\n{self.SEP}", cx=7)))
        dialog = f"  ❯ 1. Yes\n  Enter to confirm · Esc to cancel\n{self.SEP}\n❯ \n{self.SEP}"
        self.assertFalse(reaper.empty_prompt(self.state(dialog, cy=3)))
        menu = f"   ❯ 1. Exit and stop tasks\n     3. Stay\n{self.SEP}\n❯ \n"
        self.assertFalse(reaper.empty_prompt(self.state(menu, cy=3)))


class ReapRecheck(unittest.TestCase):
    """reap() acts on minutes-old facts, so it re-reads the session file before touching tmux."""

    def test_a_session_used_since_the_sweep_started_is_skipped(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        f = d / "1.json"
        s = {"file": str(f), "status_at": 1000, "pid": 1, "start": "x", "pane": "%0"}
        with mock.patch.object(reaper, "tmux") as tmux:
            f.write_text(json.dumps({"status": "idle", "statusUpdatedAt": 2000}))
            self.assertEqual(reaper.reap(s, CFG, 0), ("skipped:session-changed", []))
            f.write_text(json.dumps({"status": "busy", "statusUpdatedAt": 1000}))
            self.assertEqual(reaper.reap(s, CFG, 0), ("skipped:session-changed", []))
            f.unlink()
            self.assertEqual(reaper.reap(s, CFG, 0), ("skipped:session-file-unreadable", []))
            tmux.assert_not_called()


class RecoverExiting(unittest.TestCase):
    """A crash after /exit leaves reaped/<tmux>.json at "exiting"; the next run finishes it once."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = dict(CFG, REAPED_DIR=str(self.d / "reaped"), CLOSED_LOG=str(self.d / "closed.md"))
        s = {"tmux": "work", "name": "work", "sid": "sid-1", "sid": "sid-1", "cwd": "/w", "claims": [("o/r", "7")],
             "owned": [], "last_text": "SESSION-DONE: x", "pid": 4242, "start": "t0", "pane": "%9",
             "session_id": "$3"}
        self.rec = reaper.write_record(s, self.cfg, 0, "exiting")
        self.comments = []

    OTHER = {1: (0, "x", "launchd"), 500: (1, "x", "-zsh")}

    def recover(self, comments_existing=(), table=None):
        with mock.patch.object(reaper, "ps_table", return_value=self.OTHER if table is None else table), \
             mock.patch.object(reaper, "has_marker", side_effect=lambda ref, sid: sid in comments_existing), \
             mock.patch.object(reaper, "comment", side_effect=lambda ref, body: self.comments.append(body) or True), \
             mock.patch.object(reaper, "pane_exists", return_value=True), \
             mock.patch.object(reaper, "pane_state", return_value={"session": "work", "session_id": "$3", "alone": True, "pane_pid": 500}), \
             mock.patch.object(reaper, "tmux") as tmux:
            reaper.recover_exiting(self.cfg, 0)
            return tmux

    def test_one_run_completes_a_dead_exiting_record_and_a_second_does_nothing(self):
        tmux = self.recover()
        self.assertEqual(json.loads(self.rec.read_text())["status"], "reaped")
        self.assertEqual((self.d / "closed.md").read_text().count("sid-1"), 1)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("session-reaper:sid-1", self.comments[0])
        tmux.assert_called_once_with("kill-session", "-t", "$3")
        tmux = self.recover()
        self.assertEqual((self.d / "closed.md").read_text().count("sid-1"), 1)
        self.assertEqual(len(self.comments), 1)
        tmux.assert_not_called()

    def test_a_resumed_session_closed_again_gets_its_own_entry(self):
        # #6477: apertis-ops was closed, resumed, and closed again; its id was already in the log, so the second
        # close wrote nothing. The entry is per close (its pid), not per session id.
        (self.d / "closed.md").write_text("\n## 2026-11-01 12:00:00 session-reaper\n- work sid-1 cwd=/w issues=- — old\n")
        self.recover()
        self.recover()
        self.assertEqual((self.d / "closed.md").read_text().count("- work sid-1 "), 2)
        self.assertIn("<!-- pid:4242 -->", (self.d / "closed.md").read_text())

    def test_an_existing_marker_comment_is_not_posted_again(self):
        self.recover(comments_existing=("sid-1",))
        self.assertEqual(self.comments, [])
        self.assertEqual(json.loads(self.rec.read_text())["status"], "reaped")

    def test_a_still_running_pid_is_left_alone(self):
        with mock.patch.object(reaper, "ps_table", return_value={4242: (1, "t0", "claude")}), \
             mock.patch.object(reaper, "tmux") as tmux:
            reaper.recover_exiting(self.cfg, 0)
        tmux.assert_not_called()
        self.assertEqual(json.loads(self.rec.read_text())["status"], "exiting")

    def test_empty_ps_table_skips_recovery_and_leaves_the_record(self):
        tmux = self.recover(table={})
        tmux.assert_not_called()
        self.assertEqual(self.comments, [])
        self.assertEqual(json.loads(self.rec.read_text())["status"], "exiting")

    def test_a_new_claude_under_the_pane_blocks_recovery_and_aborts_the_record(self):
        table = dict(self.OTHER)
        table[600] = (500, "t9", "/usr/local/bin/claude --resume x")
        tmux = self.recover(table=table)
        tmux.assert_not_called()
        self.assertEqual(self.comments, [])
        self.assertEqual(json.loads(self.rec.read_text())["status"], "aborted:alive")

    def test_a_resumed_versioned_claude_binary_also_blocks_recovery(self):
        table = dict(self.OTHER)
        table[600] = (500, "t9", "/Users/x/.local/share/claude/versions/2.1.293 --resume")
        tmux = self.recover(table=table)
        tmux.assert_not_called()
        self.assertEqual(self.comments, [])
        self.assertEqual(json.loads(self.rec.read_text())["status"], "aborted:alive")

    def test_unconfirmed_marker_keeps_the_record_and_notes_it_after_24h(self):
        with mock.patch.object(reaper, "ps_table", return_value=self.OTHER), \
             mock.patch.object(reaper, "has_marker", return_value=None), \
             mock.patch.object(reaper, "comment") as comment, \
             mock.patch.object(reaper, "pane_exists", return_value=False), \
             mock.patch.object(reaper, "tmux") as tmux:
            st = self.rec.stat().st_mtime
            self.assertEqual(reaper.recover_exiting(self.cfg, st + 60), [])
            notes = reaper.recover_exiting(self.cfg, st + 25 * 3600)
        comment.assert_not_called()
        tmux.assert_not_called()
        self.assertEqual(len(notes), 1)
        self.assertIn("sid-1", notes[0])
        self.assertEqual(json.loads(self.rec.read_text())["status"], "exiting")


class HasMarker(unittest.TestCase):
    def check(self, rc, out):
        with mock.patch.object(reaper, "run", return_value=(rc, out)):
            return reaper.has_marker(("o/r", "7"), "sid-1")

    def test_tri_state(self):
        found = json.dumps({"comments": [{"body": "x <!-- session-reaper:sid-1 -->"}]})
        self.assertIs(self.check(0, found), True)
        self.assertIs(self.check(0, json.dumps({"comments": [{"body": "other"}]})), False)
        self.assertIsNone(self.check(1, ""))
        self.assertIsNone(self.check(0, "not json"))


class FinishAndReap(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = dict(CFG, REAPED_DIR=str(self.d / "reaped"), CLOSED_LOG=str(self.d / "closed.md"))

    def test_finish_close_is_false_when_gh_cannot_say_and_posts_nothing(self):
        with mock.patch.object(reaper, "has_marker", return_value=None), \
             mock.patch.object(reaper, "comment") as comment:
            ok = reaper.finish_close("work", "sid-1", "/w", [("o/r", "7")], "x", "%9", "$3", True, self.cfg, 0)
        self.assertFalse(ok)
        comment.assert_not_called()

    def test_the_close_entry_says_when_why_and_after_how_long(self):
        s = session(idle_min=75, last_text="all shipped\n\nSESSION-DONE: shipped", text_at=2, prompt_at=1)
        info = reaper.close_info(s, self.cfg, 1794435756)
        self.assertEqual((info["idle_min"], info["threshold"], info["said_done"], info["reason"]), (75, 60, True, "idle"))
        self.assertTrue(reaper.finish_close("work", "sid-1", "/w", [], "done", "%9", "$3", True, self.cfg, 0, 4242, None, close=info))
        line = [ln for ln in (self.d / "closed.md").read_text().splitlines() if ln.startswith("- work")][0]
        self.assertTrue(line.endswith("<!-- pid:4242 --> <!-- close: at=2026-11-11T22:22:36Z idle=75 threshold=60 "
                                      "said_done=true reason=idle -->"), line)

    def test_finish_close_writes_one_entry_per_close_of_the_same_session(self):
        close = lambda pid: reaper.finish_close("work", "sid-1", "/w", [], "done\n\n- next", "%9", "$3", True, self.cfg, 0, pid)
        self.assertTrue(close(4242))
        self.assertTrue(close(4242))  # a repeat of the same close (crash recovery) adds nothing
        self.assertTrue(close(5151))  # the same session, resumed and closed again
        self.assertEqual((self.d / "closed.md").read_text().count("- work sid-1 "), 2)

    def sess(self):
        f = self.d / "1.json"
        f.write_text(json.dumps({"status": "idle", "statusUpdatedAt": 1}))
        return {"file": str(f), "status_at": 1, "pid": 4242, "start": "t0", "pane": "%9", "tmux": "work",
                "name": "work", "sid": "sid-1", "cwd": "/w", "claims": [("o/r", "7")], "owned": [],
                "last_text": "x"}

    def patches(self):
        st = {"session": "work", "session_id": "$3", "alone": True, "pane_pid": 500, "screen": ""}
        table = {4242: (500, "t0", "claude"), 500: (1, "x", "-zsh")}
        return [mock.patch.object(reaper, "ps_table", return_value=table),
                mock.patch.object(reaper, "foreground", return_value=True),
                mock.patch.object(reaper, "pane_state", return_value=st),
                mock.patch.object(reaper, "empty_prompt", return_value=True),
                mock.patch.object(reaper, "protected", return_value=False),
                mock.patch.object(reaper, "tmux"),
                mock.patch.object(reaper.time, "sleep")]

    def run_reap(self, s, extra=()):
        from contextlib import ExitStack
        with ExitStack() as es:
            for m in [*self.patches(), *extra]:
                es.enter_context(m)
            return reaper.reap(s, self.cfg, 0)

    def test_close_unconfirmed_keeps_the_record_exiting(self):
        s = self.sess()
        gone = mock.patch.object(reaper, "cursor_line", return_value="❯ /exit")
        # claude vanishes from ps after Enter: first call (reap start) has it, the wait loop does not
        calls = iter([{4242: (500, "t0", "claude"), 500: (1, "x", "-zsh")}])
        def ps():
            return next(calls, {500: (1, "x", "-zsh")})
        extra = [gone, mock.patch.object(reaper, "finish_close", return_value=False)]
        from contextlib import ExitStack
        with ExitStack() as es:
            for m in self.patches()[1:] + extra:
                es.enter_context(m)
            es.enter_context(mock.patch.object(reaper, "ps_table", side_effect=ps))
            out = reaper.reap(s, self.cfg, 0)
        self.assertEqual(out[0], "skipped:close-unconfirmed")
        self.assertEqual(json.loads(s["record"].read_text())["status"], "exiting")

    def exit_wait_with_ps_timeouts(self, screen):
        """reap() with /exit sent and every ps_table call after the first timing out."""
        import itertools
        from contextlib import ExitStack
        s = self.sess()
        table = {4242: (500, "t0", "claude"), 500: (1, "x", "-zsh")}
        calls = iter([table])
        def ps():
            try:
                return next(calls)
            except StopIteration:
                raise subprocess.TimeoutExpired("ps", 60)
        st = {"session": "work", "session_id": "$3", "alone": True, "pane_pid": 500, "screen": screen}
        clock = itertools.count(1000, 5)
        tmux = mock.MagicMock()
        with ExitStack() as es:
            for m in [mock.patch.object(reaper, "ps_table", side_effect=ps),
                      mock.patch.object(reaper, "foreground", return_value=True),
                      mock.patch.object(reaper, "pane_state", return_value=st),
                      mock.patch.object(reaper, "empty_prompt", return_value=True),
                      mock.patch.object(reaper, "protected", return_value=False),
                      mock.patch.object(reaper, "cursor_line", return_value="❯ /exit"),
                      mock.patch.object(reaper, "tmux", tmux),
                      mock.patch.object(reaper.time, "sleep"),
                      mock.patch.object(reaper.time, "time", side_effect=lambda: next(clock))]:
                es.enter_context(m)
            out = reaper.reap(s, self.cfg, 0)
        return s, out, tmux

    def test_a_ps_timeout_through_the_exit_wait_closes_nothing(self):
        # claude may still run: main() marks the record aborted, so recover_exiting never acts on it
        s, out, tmux = self.exit_wait_with_ps_timeouts("")
        self.assertEqual(out[0], "skipped:exit-unconfirmed")
        self.assertNotEqual(out[0], "skipped:close-unconfirmed")
        self.assertNotIn(mock.call("kill-session", "-t", "$3"), tmux.call_args_list)

    def test_a_ps_timeout_does_not_skip_the_exit_menu_check(self):
        _, out, tmux = self.exit_wait_with_ps_timeouts(reaper.MENU_TEXT)
        self.assertIn(mock.call("send-keys", "-t", "%9", "Escape"), tmux.call_args_list)
        self.assertEqual(out[0], "skipped:menu-stuck")

    def test_an_exception_in_reap_before_claude_exits_marks_the_record_aborted(self):
        s = self.sess()
        boom = mock.patch.object(reaper, "cursor_line", side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self.run_reap(s, [boom])
        self.assertEqual(json.loads(s["record"].read_text())["status"], "aborted:exception")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class Verify(unittest.TestCase):
    """The verifier must report each failure it exists to catch, then pass once they are gone."""

    def test_reports_survivor_tmux_session_file_and_locks_then_passes(self):
        name = f"session-reaper-test-{os.getpid()}"
        subprocess.run(["tmux", "new-session", "-d", "-s", name, "sleep 300"], check=True)
        self.addCleanup(subprocess.run, ["tmux", "kill-session", "-t", f"={name}"], capture_output=True)
        child = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(child.kill)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / "session.json").write_text("{}")
        (d / "locked").write_text("")
        (d / "index.lock").write_text("")
        time.sleep(0.2)
        start = reaper.ps_table()[child.pid][1]
        pane, sid = subprocess.run(["tmux", "display", "-p", "-t", f"={name}:", "#{pane_id} #{session_id}"],
                                   capture_output=True, text=True, check=True).stdout.split()
        s = {"pid": 999999, "start": "", "tmux": name, "pane": pane, "session_id": sid,
             "killed_session": True, "file": str(d / "session.json"), "owned": [{"path": d, "gitdir": d}]}
        fails = reaper.verify(s, [(child.pid, start)])
        for needle in (f"orphan processes: {child.pid}", f"tmux pane {pane}", f"tmux session {name}",
                       "session file",
                       "is locked", "index.lock"):
            self.assertTrue(any(needle in f for f in fails), (needle, fails))

        child.kill()
        child.wait()
        subprocess.run(["tmux", "kill-session", "-t", f"={name}"], check=True)
        for f in ("session.json", "locked", "index.lock"):
            (d / f).unlink()
        self.assertEqual(reaper.verify(s, [(child.pid, start)]), [])

    def test_a_recycled_pid_is_not_a_survivor(self):
        table = {42: (1, "Sun Oct 11 00:00:00 2026", "other")}
        self.assertEqual(reaper.survivors(table, [(42, "Sat Oct 10 00:00:00 2026")]), [])


class NewKeepGates(unittest.TestCase):
    """Subagents, undelivered handoffs and the pre-exit record: gates that only ever keep a session."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cfg = dict(CFG, HANDOFF_ROOT=str(self.tmp / "handoffs"),
                        REAPED_DIR=str(self.tmp / "reaped"))

    def keep(self, **kw):
        with mock.patch.object(reaper, "worktree_state", return_value=[]):
            return reaper.decide(session(**kw), self.cfg)

    def test_a_recent_subagent_or_workflow_transcript_counts_as_activity(self):
        now = time.time()
        with mock.patch.object(reaper, "PROJECTS_DIR", self.tmp):
            for sub, age in (("subagents", 60), ("workflows/run1", 60), ("subagents", 7200)):
                d = self.tmp / "proj" / "sid1" / sub
                d.mkdir(parents=True, exist_ok=True)
                f = d / f"agent-{age}-{sub.replace('/', '-')}.jsonl"
                f.write_text("{}")
                os.utime(f, (now - age, now - age))
            self.assertEqual(reaper.subagent_activity("sid1", now, 30), 2)
            self.assertEqual(reaper.subagent_activity("other", now, 30), 0)
        self.assertIn("subagent-active", self.keep(sub_active=1))
        self.assertEqual(self.keep(sub_active=0), [])

    def test_a_pending_relay_request_keeps_nothing_any_more(self):
        """#7079: no relay requests exist, so no RELAY_DIR read and no handoff-pending:relay gate; the other gates are
        unchanged (the prompt and missing-handoff tests below)."""
        relay = self.tmp / "relay"
        relay.mkdir()
        (relay / "41-sign.json").write_text("{}")
        self.cfg = dict(self.cfg, RELAY_DIR=str(relay))  # a deployed config may still carry the key
        self.assertEqual(self.keep(), [])
        self.assertEqual(self.keep(relay_pending=["41"]), [])  # a stale key on a session is not read
        self.assertFalse(hasattr(reaper, "relay_pending"))
        for gone in ("RELAY_DIR", "RELAY_MAX_AGE_HOURS"):
            self.assertNotIn(gone, reaper.DEFAULTS)

    def test_a_question_to_a_person_on_screen_keeps_the_session(self):
        self.assertIn("handoff-pending:prompt", self.keep(screen_tail="Do you want to proceed?\n❯ 1. Yes"))
        self.assertEqual(self.keep(screen_tail="❯ \xa0"), [])

    def test_a_named_handoff_that_does_not_exist_keeps_the_session(self):
        root = self.tmp / "handoffs"
        root.mkdir()
        (root / "ready.md").write_text("x")
        text = f"SESSION-DONE: wrote {root}/ready.md, and the follow-up goes in {root}/later.md."
        self.assertEqual(reaper.missing_handoffs(self.cfg, text), [f"{root}/later.md"])
        self.assertIn("handoff-missing:later.md", self.keep(last_text=text))
        self.assertEqual(reaper.missing_handoffs(dict(self.cfg, HANDOFF_ROOT=""), text), [])

    def test_report_marks_background_only_and_new_gate_only_rows(self):
        s = session(pid=1, descendants=0, sid="abcdef0123")
        row = lambda keep: reaper.report_line(s, keep, "keep").split(" | ")  # noqa: E731
        self.assertEqual(row(["status:shell", "shell-child"])[6:8], ["yes", "-"])
        self.assertEqual(row(["subagent-active", "handoff-missing:x.md"])[6:8], ["-", "yes"])
        self.assertEqual(row(["subagent-active", "issue-open:#2"])[6:8], ["-", "-"])
        self.assertEqual(row([])[6:8], ["-", "-"])

    def test_the_record_is_written_before_exit_and_marked_after(self):
        s = session(sid="sid-1", cwd="/w", claims=[("o/r", "7")],
                    owned=[{"path": Path("/w/t"), "branch": "b"}], last_text="SESSION-DONE: ok")
        path = reaper.write_record(s, self.cfg, time.time(), "exiting")
        rec = json.loads(path.read_text())
        self.assertEqual((rec["status"], rec["sid"], rec["claims"]), ("exiting", "sid-1", ["o/r#7"]))
        self.assertEqual(rec["resume"], "tmux new-session -d -s work -c /w 'claude --resume sid-1'")
        reaper.mark_record(path, "skipped:background-tasks")
        self.assertEqual(json.loads(path.read_text())["status"], "aborted:skipped:background-tasks")
        reaper.mark_record(path, "reaped")
        self.assertEqual(json.loads(path.read_text())["status"], "reaped")


class DoneGrace(unittest.TestCase):
    """EL-T2512: a session that said it is done, after its last prompt, waits DONE_GRACE_MINUTES, not IDLE_MINUTES."""
    def setUp(self):
        self.states, self.checkby = {"1": "CLOSED"}, "CLEAR"
        self.brief = "delivery #1: closed -> none"

    def run_decide(self, mode, **kw):
        kw.setdefault("idle_min", 10)
        kw.setdefault("text_at", 2000)
        kw.setdefault("prompt_at", 1000)
        self.s = session(**kw)
        cfg = dict(CFG, DONE_GRACE=mode, CHECKBY_REPO="o/r")
        brief = lambda r, n, c, now: self.brief
        with mock.patch.object(reaper, "issue_state", side_effect=lambda r, n: self.states[n]), \
             mock.patch.object(reaper, "oracle_brief", side_effect=brief), \
             mock.patch.object(reaper, "checkby_state", side_effect=lambda r, n, c: self.checkby), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: w.get("problems", [])):
            return reaper.decide(self.s, cfg, 3000)

    def test_session_done_after_the_prompt_closes_after_the_grace(self):
        self.assertEqual(self.run_decide("apply"), [])
        self.assertEqual(self.run_decide("apply", idle_min=3), ["idle:3<5min"])

    def test_without_a_fresh_done_line_the_idle_wait_stands(self):
        self.assertEqual(self.run_decide("apply", prompt_at=2000), ["idle:10<60min"])  # prompted since
        self.assertEqual(self.run_decide("apply", last_text="shipped it"), ["idle:10<60min", "claim-unknown"])
        self.assertEqual(self.run_decide("apply", last_text="quoted: SESSION-DONE: x"),
                         ["idle:10<60min", "claim-unknown"])  # mid-line prose is not a done line
        self.assertEqual(self.run_decide("off"), ["idle:10<60min"])
        for quoted in ("- `SESSION-DONE: x`", "> SESSION-DONE: x", "`SESSION-STATE: IDLE_NO_WORK`",
                       "```\nSESSION-DONE: x\n```", "SESSION-DONE: x\nmore\nand more\nstill more"):
            self.run_decide("shadow", last_text=quoted)
            self.assertFalse(self.s.get("done_grace_shadow"), quoted)  # explained, quoted or not at the end

    def test_idle_no_work_shortens_only_the_wait(self):
        text = "nothing left\nSESSION-STATE: IDLE_NO_WORK"
        self.assertEqual(self.run_decide("apply", last_text=text, claims=[("o/r", "1")]), [])
        self.assertEqual(self.run_decide("apply", last_text=text), ["claim-unknown"])  # not a done line by itself

    def test_every_other_gate_still_holds(self):
        wt = {"path": Path("/x/wt"), "problems": ["uncommitted:wt"]}
        self.assertEqual(self.run_decide("apply", owned=[wt]), ["uncommitted:wt"])
        self.assertEqual(self.run_decide("apply", bg_shells=[1]), ["shell-child"])
        self.checkby, self.states["1"] = "OPEN", "OPEN"
        self.brief = "delivery #1: pr -> agent x\n  claimant: claude session sid-1; the step is that session's: hand it over"
        self.assertEqual(self.run_decide("apply", claims=[("o/r", "1")]), ["card-open:#1", "check-by-open"])

    def test_a_claim_handed_to_another_live_session_carries_its_check_by(self):
        self.checkby = "OPEN"
        handed = "delivery #1: pr -> agent x\n  claimant: claude session pr-drain-1 (pr-drain); the step is that session's: hand it over"
        # the card reads back closed (stima-api#11279: an open one keeps a done session whatever its check-by)
        with mock.patch.object(reaper, "issue_state", return_value="CLOSED"), \
             mock.patch.object(reaper, "oracle_brief", return_value=handed), \
             mock.patch.object(reaper, "checkby_state", side_effect=lambda r, n, c: self.checkby), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            cfg = dict(CFG, CHECKBY_REPO="o/r")
            live = session(claims=[("o/r", "1")], other_sids=("pr-drain-1",))
            gone = session(claims=[("o/r", "1")], other_sids=())
            self.assertEqual(reaper.decide(live, cfg, 3000), [])
            self.assertEqual(reaper.decide(gone, cfg, 3000), ["check-by-open"])  # claimant not live: unknown, kept
            own = session(claims=[("o/r", "1")], other_sids=("pr-drain-1",),
                          owned=[{"path": Path("/x/wt"), "marker": "pr-drain-1"}])
            self.assertEqual(reaper.decide(own, cfg, 3000), ["check-by-open"])  # its own marker: its check-by

    def test_a_claim_outside_the_checkby_repo_has_no_check_by(self):
        self.states["7"] = "CLOSED"
        self.checkby = "UNKNOWN"
        self.assertEqual(self.run_decide("apply", claims=[("o/docs", "7")]), [])
        self.states["7"] = "OPEN"  # stima-api#11279: no check-by there, but the open card keeps it
        self.assertEqual(self.run_decide("apply", claims=[("o/docs", "7")]), ["card-open:#7"])
        self.states["7"] = "CLOSED"
        self.brief = "delivery #7: pr -> agent x\n  claimant: claude session sid-1; the step is that session's: hand it over"
        self.assertEqual(self.run_decide("apply", claims=[("o/r", "7")]), ["check-by-unknown"])

    def test_shadow_reports_would_close_and_keeps(self):
        self.assertEqual(self.run_decide("shadow"), ["idle:10<60min"])
        self.assertTrue(self.s.get("done_grace_shadow"))
        self.assertIn("would-close: done grace (shadow)", reaper.report_line(
            dict(self.s, pid=1, descendants=0), ["idle:10<60min"], "would-close"))
        self.run_decide("shadow", bg_shells=[1])
        self.assertFalse(self.s.get("done_grace_shadow"))
        self.run_decide("shadow", idle_min=3)
        self.assertFalse(self.s.get("done_grace_shadow"))

    def test_transcript_records_when_the_text_was_written(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        p = Path(d) / "t.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in [
            {"type": "user", "timestamp": "2026-10-11T00:00:00.000Z", "message": {"content": "go"}},
            {"type": "assistant", "timestamp": "2026-10-11T00:05:00.000Z",
             "message": {"content": [{"type": "text", "text": "SESSION-DONE: done"}]}},
            {"type": "assistant", "timestamp": "2026-10-11T00:06:00.000Z",
             "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}]) + "\n")
        now = reaper.calendar.timegm((2026, 10, 11, 0, 10, 0, 0, 0, 0))
        f = reaper.transcript_facts(p, now)
        self.assertFalse(reaper.said_done(f))  # a tool call came after the done text: still working
        lines = p.read_text().splitlines()
        p.write_text("\n".join(lines[:2]) + "\n")
        f = reaper.transcript_facts(p, now)
        self.assertEqual(f["text_at"] - f["prompt_at"], 300)
        self.assertTrue(reaper.said_done(f))


class WaitingUntil(unittest.TestCase):
    """EL-T2520: a reply that ends on an alarm closes under the grace only with no open work; else FALSE_WAITING."""
    WAIT = "checked it\nSESSION-STATE: WAITING_UNTIL=2026-10-31T09:00:00Z — the dispatcher wakes it"
    OWN = "delivery #{n}: pr-open (none) -> agent {step}  [x]\n  check-by {at}: x\n  claimant: claude session sid-1; the step is that session's: hand it over"
    # the oracle's real shape for a step that waits on an event (delivery_state.py 6702 --brief, 2026-10-30 09:59Z)
    WAITS = ("delivery #{n}: pr-open (none) -> wait auto-merge  [781beaabc01cfc73]\n  auto-merge is armed on #6703\n"
             "  wake: #6703 merged by GitHub\n  owner: github-auto-merge wakes it; no watcher needed, and the session may end")
    WT = {"path": Path("/x/wt"), "repo": "/r", "branch": "feat/x", "marker": "m-1"}

    def setUp(self):
        self.prs, self.brief = [], None

    def run_decide(self, mode, **kw):
        kw.setdefault("last_text", self.WAIT)
        kw.setdefault("idle_min", 10)
        kw.setdefault("text_at", 2000)
        kw.setdefault("prompt_at", 1000)
        kw.setdefault("descendants", 0)
        kw.setdefault("owned", [dict(self.WT)])
        kw.setdefault("cwd", "/x/wt")
        self.s = session(**kw)
        cfg = dict(CFG, DONE_GRACE=mode, CHECKBY_REPO="o/r")
        with mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, now: self.brief), \
             mock.patch.object(reaper, "checkby_state", return_value="OPEN"), \
             mock.patch.object(reaper, "open_prs", side_effect=lambda s: list(self.prs)), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: w.get("problems", [])):
            return reaper.decide(self.s, cfg, reaper.calendar.timegm((2026, 10, 30, 10, 0, 0, 0, 0, 0)))

    def test_a_pure_alarm_closes_after_the_grace(self):
        self.assertEqual(self.run_decide("apply"), [])
        self.assertEqual(self.run_decide("apply", idle_min=3), ["idle:3<5min"])
        self.assertIsNone(self.s.get("false_waiting"))

    def test_a_claim_that_waits_on_an_event_is_the_alarm(self):
        self.brief = self.WAITS.format(n=7)
        self.assertEqual(self.run_decide("apply", claims=[("o/r", "7")]), [])
        self.brief = self.OWN.format(n=7, step="check-by", at="2026-10-30T05:00Z")  # due: the oracle says agent
        self.assertEqual(self.run_decide("apply", claims=[("o/r", "7")]), ["owed-step:#7"])
        self.assertEqual(self.s["false_waiting"], ["owed-step:#7"])
        self.brief = self.OWN.format(n=7, step="repair-ci", at="2026-10-31T09:00Z")  # a red gate is not an alarm
        self.assertEqual(self.run_decide("apply", claims=[("o/r", "7")]), ["owed-step:#7"])

    def test_open_work_is_false_waiting_and_never_closes(self):
        self.prs = ["open-pr:o/r#5"]
        self.assertEqual(self.run_decide("apply"), ["open-pr:o/r#5"])
        self.assertEqual(self.s["false_waiting"], ["open-pr:o/r#5"])
        self.prs = ["open-pr-unknown:feat/x"]
        self.assertEqual(self.run_decide("apply"), ["open-pr-unknown:feat/x"])
        self.prs = []
        wt = {"path": Path("/x/wt"), "problems": ["unpushed:wt"]}
        self.assertEqual(self.run_decide("apply", owned=[wt]), ["unpushed:wt"])
        self.assertEqual(self.s["false_waiting"], ["unpushed:wt"])

    def test_a_claim_less_alarm_carries_the_noclaim_gates(self):
        """Review of 4764bdf: the alarm stands in for claim-unknown, so every noclaim_clear() gate but the SESSION-DONE line holds."""
        self.assertEqual(self.run_decide("apply", owned=[], cwd="/repo"), ["open-pr-unknown:no-worktree"])
        self.assertEqual(self.s["false_waiting"], ["open-pr-unknown:no-worktree"])
        self.assertEqual(self.run_decide("apply", descendants=1), ["child-process"])
        self.assertEqual(self.run_decide("apply", descendants=None), ["child-process"])  # unread counts as one
        self.assertEqual(self.run_decide("apply", cwd="/repo"), [])  # a clean cwd outside its worktrees
        self.assertEqual(self.run_decide("apply", owned=[], cwd=None), ["open-pr-unknown:no-worktree"])
        with mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: ["uncommitted:repo"]), \
             mock.patch.object(reaper, "open_prs", return_value=[]), \
             mock.patch.object(reaper, "oracle_brief", return_value=None):
            s = session(last_text=self.WAIT, descendants=0, owned=[dict(self.WT)], cwd="/repo")
            self.assertIn("uncommitted:repo", reaper.waiting_keeps(
                s, dict(CFG, CHECKBY_REPO="o/r"), reaper.calendar.timegm((2026, 10, 30, 10, 0, 0))))
        # stima-api#12453 Q3: decide() keeps the name itself as well as the alarm's own gate
        self.assertEqual(self.run_decide("apply", tmux="homepage", name="homepage"), ["never-close:homepage", "never-close"])
        self.brief = self.OWN.format(n=909, step="repair", at="2026-10-31T09:00Z")  # a claim it names, no branch
        self.assertEqual(self.run_decide("apply", last_text="fixing #909\n" + self.WAIT), ["named-claim:#909"])

    def test_a_claimed_session_past_the_idle_wait_keeps_mains_path(self):
        """Review of 8eeb559: a passed alarm must not keep a claimed session main would close."""
        late = self.WAIT.replace("2026-10-31T09:00:00Z", "2026-10-30T09:00Z")
        self.brief = self.WAITS.format(n=7)
        self.assertEqual(self.run_decide("apply", last_text=late, claims=[("o/r", "7")], idle_min=90), [])
        self.assertEqual(self.run_decide("apply", last_text=late, claims=[("o/r", "7")]), ["alarm-passed"])

    def test_a_passed_or_unread_alarm_keeps(self):
        late = self.WAIT.replace("2026-10-31T09:00:00Z", "2026-10-30T09:00Z")
        self.assertEqual(self.run_decide("apply", last_text=late), ["alarm-passed"])
        self.assertEqual(self.s["false_waiting"], ["alarm-passed"])
        bad = self.WAIT.replace("2026-10-31T09:00:00Z", "2026-13-45T99:00Z")
        self.assertEqual(self.run_decide("apply", last_text=bad), ["alarm-passed"])

    def test_off_never_asks_github(self):
        calls = []
        with mock.patch.object(reaper, "waiting_keeps", side_effect=lambda *a: calls.append(a) or []):
            self.run_decide("off", idle_min=90)
        self.assertEqual(calls, [])

    def test_shadow_and_off_close_nothing_and_still_report(self):
        self.assertEqual(self.run_decide("shadow", idle_min=90), ["claim-unknown"])
        self.assertTrue(self.s.get("done_grace_shadow"))
        self.prs = ["open-pr:o/r#5"]
        self.assertEqual(self.run_decide("shadow", idle_min=90), ["claim-unknown"])
        self.assertEqual(self.s["false_waiting"], ["open-pr:o/r#5"])
        self.assertFalse(self.s.get("done_grace_shadow"))
        self.assertIn("FALSE_WAITING: open-pr:o/r#5", reaper.report_line(
            dict(self.s, pid=1, descendants=0), ["claim-unknown"], "keep"))
        self.assertEqual(self.run_decide("off", idle_min=90), ["claim-unknown"])
        self.assertIsNone(self.s.get("false_waiting"))  # off asks GitHub nothing; only keep's own reasons show
        self.assertEqual(self.run_decide("off", idle_min=90, owned=[dict(self.WT, problems=["unpushed:wt"])]),
                         ["claim-unknown", "unpushed:wt"])
        self.assertEqual(self.s["false_waiting"], ["unpushed:wt"])

    def test_only_a_bare_fresh_alarm_counts(self):
        for text, kw in (("- `SESSION-STATE: WAITING_UNTIL=2026-10-31T09:00:00Z`", {}),
                         ("SESSION-STATE: WAITING_UNTIL=soon", {}), (self.WAIT, {"prompt_at": 3000})):
            self.assertEqual(self.run_decide("apply", last_text=text, **kw), ["idle:10<60min", "claim-unknown"], text)
        both = self.WAIT + "\nSESSION-DONE: nothing left"
        self.assertFalse(reaper.said_waiting(dict(last_text=both, text_at=2, prompt_at=1)))  # a done reply is done

    def test_a_waiting_line_before_the_compact_line_is_still_a_waiting_session(self):
        # Every reply ends on a `/compact <keep-list>` line (Context Rule), so the alarm is normally second to last.
        text = self.WAIT + "\n\n`/compact PR #7106 head abc, check-by 2026-10-31T09:00Z`"
        self.assertTrue(reaper.said_waiting(dict(last_text=text, text_at=2, prompt_at=1)))

    def test_open_prs_reads_each_worktree_branch(self):
        reaper._pr_cache.clear()
        self.addCleanup(reaper._pr_cache.clear)
        owned = [{"repo": "/r", "branch": "feat/a"}, {"repo": "/r", "branch": "feat/b"}, {"repo": "/r", "branch": "main"}]
        answers = {"feat/a": (0, "12\n"), "feat/b": (1, "")}
        with mock.patch.object(reaper, "gh_repo", return_value="o/r"), \
             mock.patch.object(reaper, "run", side_effect=lambda cmd, timeout=30, cwd=None: answers[cmd[cmd.index("--head") + 1]]):
            self.assertEqual(reaper.open_prs({"owned": owned}), ["open-pr:o/r#12", "open-pr-unknown:feat/b"])
            detached = [{"repo": "/r", "branch": "c06cce66eb16", "path": Path("/x/wt-6703")}]
            self.assertEqual(reaper.open_prs({"owned": detached}), ["open-pr-unknown:wt-6703"])

    def test_a_worktree_less_session_reads_the_prs_of_the_issues_it_names(self):
        """EL-LEO-T2570: sre works #6500 from the primary checkout; its PR #6806 is named, not `no-worktree`."""
        reaper._pr_cache.clear()
        self.addCleanup(reaper._pr_cache.clear)
        cfg = dict(CFG, CHECKBY_REPO="o/r")
        s = session(name="sre", last_text="working #6500, PR open\n" + self.WAIT, descendants=0, owned=[], cwd=None)
        calls = []
        answers = {"6500": (0, "6806\n")}

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd)
            return answers.get(cmd[cmd.index("--search") + 1].split()[0], (1, ""))
        with mock.patch.object(reaper, "run", side_effect=fake), \
             mock.patch.object(reaper, "oracle_brief", return_value=None):
            keep = reaper.waiting_keeps(s, cfg, reaper.calendar.timegm((2026, 10, 30, 10, 0, 0)))
            self.assertIn("open-pr:o/r#6806", keep)
            self.assertNotIn("open-pr-unknown:no-worktree", keep)
            self.assertEqual(calls[0][:6], ["gh", "pr", "list", "-R", "o/r", "--state"])
            self.assertIn("6500 in:title,body", calls[0])
            reaper.waiting_keeps(s, cfg, reaper.calendar.timegm((2026, 10, 30, 10, 0, 0)))
            self.assertEqual(len(calls), 1)  # cached
            reaper._pr_cache.clear()
            answers["6500"] = (1, "")  # GitHub cannot say: the lossy label stays
            self.assertEqual(reaper.named_open_prs(s, cfg), ["open-pr-unknown:no-worktree"])
            answers["6500"] = (0, "")  # asked and none open: still kept, a PR on an unnamed issue is invisible here
            reaper._pr_cache.clear()
            self.assertEqual(reaper.named_open_prs(s, cfg), ["open-pr-unknown:no-worktree"])
            calls.clear()
            self.assertEqual(reaper.named_open_prs(session(last_text=self.WAIT, owned=[]), cfg),
                             ["open-pr-unknown:no-worktree"])  # nothing named
            self.assertEqual(calls, [])

    def test_named_issue_lookups_are_bounded_and_a_failed_one_keeps_the_hits(self):
        reaper._pr_cache.clear()
        self.addCleanup(reaper._pr_cache.clear)
        cfg = dict(CFG, CHECKBY_REPO="o/r")
        s = session(last_text="#1001 #1002 #1003 #1004 #1005 #1006 #1007", owned=[])
        calls = []

        def fake(cmd, timeout=30, cwd=None):
            calls.append(cmd[cmd.index("--search") + 1].split()[0])
            return (0, "77\n") if calls[-1] == "1001" else (1, "")
        with mock.patch.object(reaper, "run", side_effect=fake):
            self.assertEqual(reaper.named_open_prs(s, cfg), ["open-pr:o/r#77", "open-pr-unknown:no-worktree"])
        self.assertEqual(calls, ["1001", "1002", "1003", "1004", "1005"])


class NudgeRemoved(unittest.TestCase):
    """stima-api #7079: the ROUTE nudge (a line in ops-dispatch's events.log for an idle session kept by open work) is
    gone; the reaper writes no events log and carries no nudge state."""

    def test_no_nudge_code_or_settings_remain(self):
        self.assertFalse(hasattr(reaper, "nudge_events"))
        for gone in ("NUDGE_EVENTS", "NUDGE_STATE"):
            self.assertNotIn(gone, reaper.DEFAULTS)
        self.assertNotIn("ROUTE", Path(reaper.__file__).read_text())


class IdleList(unittest.TestCase):
    """The idle list is a report: who is listed, off by default; it posts to no inbox."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        p = mock.patch.object(reaper, "HOME", self.tmp)
        p.start()
        self.addCleanup(p.stop)
        self.cfg = dict(CFG, IDLE_LIST_HOURS="6", IDLE_LIST_FILE=str(self.tmp / "list.md"), IDLE_LIST_EXCLUDE="skip-*")
        self.now = time.mktime((2026, 10, 16, 12, 0, 0, 0, 0, -1))

    def listed(self, cfg=None, now=None, **kw):
        s = session(sid="abcdef0123", **kw)
        reaper.idle_list(cfg or self.cfg, [(s, [], kw.get("outcome", "keep"))], now or self.now)
        return "abcdef01" in (self.tmp / "list.md").read_text()

    def test_idle_seven_hours_without_claims_is_listed_even_when_protected(self):
        self.assertTrue(self.listed(idle_min=420))
        self.assertTrue(self.listed(idle_min=420, tmux="keep-me"))

    def test_a_claimed_issue_keeps_it_off_the_list(self):
        self.assertFalse(self.listed(idle_min=420, claims=[("o/r", "1")]))

    def test_below_the_threshold_is_not_listed(self):
        self.assertFalse(self.listed(idle_min=300))

    def test_excluded_busy_and_reaped_sessions_are_not_listed(self):
        self.assertFalse(self.listed(idle_min=420, tmux="skip-me"))
        self.assertFalse(self.listed(idle_min=420, status="busy"))
        self.assertFalse(self.listed(idle_min=420, outcome="reaped, verified"))

    def test_the_list_is_a_file_only_and_nothing_is_posted_to_an_inbox(self):
        """#7079: the once-a-day IDLE_LIST_INBOX post is gone; a deployed config that still names it is ignored."""
        cfg = dict(self.cfg, IDLE_LIST_INBOX=str(self.tmp / "inbox.md"))
        self.assertNotIn("IDLE_LIST_INBOX", reaper.DEFAULTS)
        self.listed(cfg=cfg, idle_min=420)
        self.listed(cfg=cfg, idle_min=420, now=self.now + 86400)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["list.md"])
        self.assertNotIn("IDLE-SESSIONS", (self.tmp / "list.md").read_text())

    def test_an_empty_list_says_none(self):
        self.listed(idle_min=10)
        self.assertIn("\nnone\n", (self.tmp / "list.md").read_text())

    def test_off_by_default_writes_nothing(self):
        self.assertEqual(reaper.DEFAULTS["IDLE_LIST_HOURS"], "0")
        reaper.idle_list(dict(self.cfg, IDLE_LIST_HOURS="0"), [(session(sid="abcdef0123", idle_min=900), [], "keep")],
                         self.now)
        self.assertEqual(list(self.tmp.iterdir()), [])


REPO = "theQuert/stima-api"
STOP6432 = ("delivery #5630: reviewed (backend) -> stop no-production-authority  [d]\n"
            "  stop: no-production-authority (reported)\n  BLOCKED:#6432 main allowed_signers trusts only retired keys")


class ShadowVerdict(unittest.TestCase):
    """#6477: `would-close` and `blocked: #N` are report-only views of a session decide() keeps."""

    def view(self, briefs=None, wt_problems=(), now=NOW0, force_keep=None, **kw):
        briefs = briefs or {}
        s = session(**dict(dict(last_text="", cwd="/work/x"), **kw))
        s.setdefault("other_sids", [])
        with mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: briefs.get(n)), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "checkby_state", return_value="CLEAR"), \
             mock.patch.object(reaper, "worktree_state",
                               side_effect=lambda w, c: list(wt_problems) + w.get("problems", [])):
            keep = reaper.decide(s, CFG, now)
            return keep, reaper.shadow_verdict(s, CFG, force_keep or keep, now)

    SEC_P1 = ("Merged the authorization fix. No open scope: the reaper can close this session.")

    def test_sec_p1_like_session_without_a_worktree_would_close(self):
        keep, v = self.view(last_text=self.SEC_P1, name="sec-p1", tmux="sec-p1")
        self.assertEqual(keep, ["waiting", "claim-unknown"])
        self.assertEqual(v["would_close"], "no claim, close line")

    def test_openlux_like_session_would_close_and_names_no_issue(self):
        keep, v = self.view(last_text="OpenLux supply approved by the founder.\nIDLE-no-scope", name="openlux-supply",
                            tmux="openlux-supply")
        self.assertEqual(v["would_close"], "no claim, close line")
        self.assertEqual(v["blocked"], [])

    def test_all_ended_worktree_claims_with_a_waiting_keyword_would_close(self):
        keep, v = self.view({"9": ENDED}, last_text="PR approved, merged.", claims=[(REPO, "9")])
        self.assertEqual(keep, ["waiting-keyword"])
        self.assertEqual(v["would_close"], "all claims ended")

    def test_session_done_beats_a_waiting_word_6840(self):
        # gtm-content: a done reply that also says WAITING was kept as `waiting-keyword` forever
        keep, _ = self.view({"9": ENDED}, last_text="PR approved, merged.\nSESSION-DONE: nothing left",
                            claims=[(REPO, "9")])
        self.assertNotIn("waiting-keyword", keep)
        self.assertNotIn("waiting", keep)
        keep, _ = self.view({"9": ENDED}, last_text="PR approved, merged.", claims=[(REPO, "9")])
        self.assertEqual(keep, ["waiting-keyword"])  # the same reply without SESSION-DONE keeps its hint

    def test_session_done_with_a_check_by_ahead_still_keeps_the_waiting_word_6840(self):
        keep, _ = self.view({"9": ENDED}, last_text="PR approved, merged; check-by 2099-01-01T00:00Z\nSESSION-DONE: nothing left",
                            claims=[(REPO, "9")])
        self.assertIn("waiting-keyword", keep)

    def test_session_done_keeps_open_pr_and_actual_person_waits_6840(self):
        keep, _ = self.view({"9": ENDED}, last_text="PR #138 approved, awaiting merge.\nSESSION-DONE: nothing left",
                            claims=[(REPO, "9")])
        self.assertIn("waiting-keyword", keep)
        keep, _ = self.view({"5630": STOP6432}, last_text="Needs authorization.\nSESSION-DONE: staged",
                            claims=[(REPO, "5630")])
        self.assertIn("waiting", keep)

    def test_session_done_does_not_infer_every_pr_merged_from_one_word_6840(self):
        for line in ("PR #138 approved but not merged.",
                     "PR #137 merged; PR #138 awaiting approval."):
            with self.subTest(line=line):
                keep, _ = self.view({"9": ENDED}, last_text=line + "\nSESSION-DONE: nothing left",
                                    claims=[(REPO, "9")])
                self.assertIn("waiting-keyword", keep)
                self.assertEqual(reaper.live_work(line, NOW0), "open-pr-named")

    def test_session_done_accepts_an_unambiguously_merged_pr_6840(self):
        # the card reads back closed (stima-api#11279: an open card keeps a done session)
        with mock.patch.object(reaper, "claim_card_state", return_value="closed"):
            keep, _ = self.view({"9": ENDED}, last_text="PR #138 approved and merged.\nSESSION-DONE: nothing left",
                                claims=[(REPO, "9")])
        self.assertEqual(keep, [])

    def test_a_claim_the_oracle_names_to_this_session_is_found_and_keeps_it(self):
        # no worktree: the claim only exists as `claimant: claude session sid-1` on the issue the text names
        keep, v = self.view({"6200": MINE}, last_text=self.SEC_P1 + " Follow-up in #6200.")
        self.assertEqual(v["claims"], [(REPO, "6200")])
        self.assertEqual(v["would_close"], "")

    def test_an_issue_claimed_by_another_session_is_not_this_sessions_claim(self):
        keep, v = self.view({"6200": OTHER}, last_text=self.SEC_P1 + " See #6200.")
        self.assertEqual(v["claims"], [])
        self.assertEqual(v["would_close"], "no claim, close line")

    def test_an_owed_or_unknown_claim_is_never_would_close(self):
        for brief in (MINE, None):
            with self.subTest(brief):
                _, v = self.view({"9": brief}, last_text="approved and merged", claims=[(REPO, "9")])
                self.assertEqual(v["would_close"], "")

    def test_one_ended_claim_beside_an_owed_one_is_not_would_close(self):
        # force_keep isolates the claim rule: decide() would add owed-step:#10 and end the question earlier
        _, v = self.view({"9": ENDED, "10": MINE}, last_text="approved and merged", claims=[(REPO, "9"), (REPO, "10")],
                         force_keep=["waiting-keyword"])
        self.assertEqual(v["would_close"], "")

    def test_the_report_row_carries_blocked_and_would_close(self):
        s = session(pid=1, descendants=0, blocked=["6432", "5630"], would_close="")
        self.assertIn("waiting, blocked: #6432, blocked: #5630 |", reaper.report_line(s, ["waiting"], "keep"))
        s["would_close"] = "no claim, close line"
        self.assertIn("would-close: no claim, close line", reaper.report_line(s, ["claim-unknown"], "would-close"))

    def test_auth_audit_like_session_is_kept_blocked_on_6432(self):
        keep, v = self.view(last_text="Waiting for authorization. BLOCKED:#6432", name="auth-audit", tmux="auth-audit")
        self.assertEqual(keep, ["waiting", "claim-unknown"])
        self.assertEqual(v["blocked"], ["6432"])
        self.assertEqual(v["would_close"], "")

    def test_release_owner_like_session_with_a_background_shell_is_kept_blocked(self):
        keep, v = self.view(last_text="No open scope. BLOCKED:#6432 until the signers are fixed.", bg_shells=[77])
        self.assertIn("shell-child", keep)
        self.assertEqual((v["would_close"], v["blocked"]), ("", ["6432"]))

    def test_a_claims_oracle_stop_names_the_blocking_issue_and_is_a_person_step(self):
        keep, v = self.view({"5630": STOP6432}, last_text="staged; needs authorization", claims=[(REPO, "5630")])
        self.assertIn("waiting", keep)  # a person step: the keyword still counts
        self.assertEqual((v["would_close"], v["blocked"]), ("", ["6432"]))

    def test_the_waiting_keyword_is_only_a_hint_without_a_person_step(self):
        keep, _ = self.view({"9": MINE}, last_text="needs approval", claims=[(REPO, "9")], status="busy")
        self.assertEqual(keep, ["status:busy", "waiting-keyword", "issue-open:#9"])
        keep, _ = self.view({"9": MINE}, last_text="needs approval", claims=[])
        self.assertIn("waiting", keep)

    def test_a_question_to_a_person_is_still_waiting_with_claims(self):
        keep, v = self.view({"9": ENDED}, last_text="all done", claims=[(REPO, "9")], asking=True)
        self.assertEqual(keep, ["waiting"])
        self.assertEqual(v["would_close"], "")

    def test_uncommitted_or_unpushed_work_is_never_would_close(self):
        for kw, probs in ((dict(owned=[{"path": Path("/w/a"), "problems": ["uncommitted:a"]}]), ()),
                          (dict(owned=[{"path": Path("/w/a"), "problems": ["unpushed:a"]}]), ()),
                          (dict(), ["uncommitted:x"])):  # the cwd itself is dirty, no worktree owned
            with self.subTest(kw=kw, cwd_problems=probs):
                _, v = self.view(last_text=self.SEC_P1, wt_problems=probs, **kw)
                self.assertEqual(v["would_close"], "")

    def test_no_other_gate_is_overridden(self):
        cases = {"background child": dict(bg_shells=[1]), "not idle long enough": dict(idle_min=30),
                 "busy": dict(status="busy"), "protected": dict(tmux="keep-me"), "uiux": dict(tmux="uiux-1"),
                 "homepage by name": dict(name="Homepage"), "subagent": dict(sub_active=2),
                 "loop": dict(loop=True), "scheduled": dict(crons=1), "prompt": dict(screen_tail="do you want to proceed")}
        for label, kw in cases.items():
            with self.subTest(label):
                _, v = self.view(last_text=self.SEC_P1, **kw)
                self.assertEqual(v["would_close"], "")

    def test_the_verdict_itself_refuses_a_background_child_whatever_the_keep_list_says(self):
        _, v = self.view(last_text=self.SEC_P1, bg_shells=[1], force_keep=["waiting"])
        self.assertEqual(v["would_close"], "")

    def test_a_kept_session_without_a_close_line_is_not_would_close(self):
        _, v = self.view(last_text="I am waiting for your approval of the plan.")
        self.assertEqual(v["would_close"], "")


    def test_progress_or_conditional_wording_is_not_a_close_line(self):
        for text in ("Done with step 1. Waiting for Leo to approve the payment.",
                     "done: patch staged, needs authorization",
                     "The PR can be closed once Leo approves",
                     "Nothing left for me until you approve"):
            with self.subTest(text):
                _, v = self.view(last_text=text)
                self.assertEqual(v["would_close"], "")

    def test_the_named_issue_lookups_run_only_for_a_candidate(self):
        calls = []
        with mock.patch.object(reaper, "oracle_claims", side_effect=lambda *a: calls.append(1) or []):
            self.view(last_text=self.SEC_P1 + " See #6200.", bg_shells=[1])
            self.assertEqual(calls, [])
            self.view(last_text=self.SEC_P1 + " See #6200.")
            self.assertEqual(calls, [1])

    GTM = ("SESSION-DONE: 剩 #6802 和 docs #49 等創辦人 go，#6747 等 merge-gate…\n"
           "check-by wakes at 2026-10-31T08:00Z and 12:00Z")

    def test_a_done_line_beside_live_work_is_not_would_close(self):
        """EL-LEO-T2570: gtm-content's last text states work that remains; a claim-less close line must not close it."""
        soft = ["claim-unknown"]
        _, v = self.view(last_text=self.GTM, name="gtm-content", tmux="gtm-content", force_keep=soft)
        self.assertEqual(v["would_close"], "")
        for text in ("SESSION-DONE: 剩 #6802 等創辦人 go", "SESSION-DONE: Remaining: #6802 awaits review",
                     "Opened PR #6806.\nSESSION-DONE: handed off", "SESSION-DONE: handed off, 待 merge",
                     "SESSION-DONE: ok\nSESSION-STATE: WAITING_UNTIL=2026-10-28T01:00Z"):
            with self.subTest(text):
                _, v = self.view(last_text=text, force_keep=soft)
                self.assertEqual(v["would_close"], "")

    # The live sec-p1 reply, cut to what decides (#6477 round 7): a handover note naming auth-audit's open PR.
    HANDOVER = ("#6568 的授權確認已記下。\n"
                "- 沒有 owner 的項目：#5449 的 PR #6186 被判需要 relay，這筆我只記在摘要裡，沒有動。\n"
                "SESSION-DONE: 無 claim、無未推送、無背景工作。#5449 歸 auth-audit")

    def verdict_with_head(self, text, head, rc=0, other_claims=frozenset({(REPO, "5449")})):
        """shadow_verdict for a claim-less session whose `gh pr view` answers `head` with exit `rc`."""
        with mock.patch.object(reaper, "run", return_value=(rc, head + "\n")) as run, \
             mock.patch.dict(reaper._pr_cache, clear=True):
            _, v = self.view(last_text=text, force_keep=["claim-unknown"], other_claims=other_claims)
        return v, run

    def test_a_pr_another_live_session_claims_is_a_handover_not_live_work(self):
        v, run = self.verdict_with_head(self.HANDOVER, "claude/5449-router-split")
        self.assertEqual(v["would_close"], "no claim, close line")
        self.assertEqual(run.call_args[0][0][:3], ["gh", "pr", "view"])

    def test_a_pr_nobody_else_is_shown_to_claim_stays_live_work(self):
        for case, head, rc, others in (("no live session claims it", "claude/5449-router-split", 0, frozenset()),
                                       ("another issue's claim", "claude/5449-router-split", 0,
                                        frozenset({(REPO, "6432")})),
                                       ("its branch names no issue", "router-split", 0, frozenset({(REPO, "5449")})),
                                       ("GitHub cannot answer", "", 1, frozenset({(REPO, "5449")}))):
            with self.subTest(case):
                v, _ = self.verdict_with_head(self.HANDOVER, head, rc, others)
                self.assertEqual(v["would_close"], "")

    def test_a_foreign_pr_hides_no_other_live_work(self):
        for text in (self.HANDOVER + "\ncheck-by 2099-01-01T00:00Z: mine", "PR #6186 and PR #7000 are open\nSESSION-DONE: ok",
                     "PR #6186 merged, my PR #7000 is open\nSESSION-DONE: ok",
                     "SESSION-DONE: 剩 #7000 等 review\nPR #6186 is auth-audit's"):
            with self.subTest(text):
                calls = iter([(0, "claude/5449-router-split\n"), (0, "claude/7000-other\n")] * 2)
                with mock.patch.object(reaper, "run", side_effect=lambda *a, **k: next(calls)), \
                     mock.patch.dict(reaper._pr_cache, clear=True):
                    _, v = self.view(last_text=text, force_keep=["claim-unknown"],
                                     other_claims=frozenset({(REPO, "5449")}))
                self.assertEqual(v["would_close"], "")

    def test_a_stated_wake_ahead_is_not_would_close_in_any_words(self):
        # The live cve-6725 reply, round 8: no close line, idle past 8h, and a wake named without `check-by`.
        wake = "#6725 目前沒有可做的待辦：要等 founder，否則就等 ops-dispatch 在 2026-10-28T06:00Z 喚醒做 vendor 讀取。"
        idle = {"force_keep": ["claim-unknown"], "status": "idle", "idle_min": 500}
        _, v = self.view(last_text=wake, **idle)
        self.assertEqual(v["would_close"], "")
        _, v = self.view(last_text=wake.replace("2026-10-28", "2026-10-26"), **idle)
        self.assertEqual(v["would_close"], "no claim, idle 8h, no close line")  # the same reply once its wake has passed
        _, v = self.view(last_text=wake + "\nSESSION-DONE: ops-dispatch wakes it at 2026-10-28T06:00Z", **idle)
        self.assertEqual(v["would_close"], "no claim, close line")  # the close line names who wakes it
        self.assertEqual(reaper.live_work(wake, NOW0), "")  # decide() reads this one, and it must not move

    def test_a_person_wait_with_no_close_line_stays_kept(self):
        # The live apertis-ops reply: the keyword is a real wait, and nothing here says the session is done.
        _, v = self.view(last_text="session-todo 這份清單我也還沒動，等你說可以繼續，我再更新我的那幾列。",
                         other_claims=frozenset({(REPO, "5449")}), force_keep=["waiting", "claim-unknown"])
        self.assertEqual(v["would_close"], "")

    def test_the_real_close_path_does_not_read_foreign_prs(self):
        """decide()'s return value is cc-selfpush's contract, and would-close is report-only in this revision."""
        with mock.patch.object(reaper, "foreign_prs", side_effect=AssertionError("read by decide()")), \
             mock.patch.dict(reaper._pr_cache, clear=True):
            s = session(last_text=self.HANDOVER, cwd="/work/x", other_sids=[], other_claims={(REPO, "5449")})
            with mock.patch.object(reaper, "oracle_brief", return_value=None), \
                 mock.patch.object(reaper, "worktree_state", return_value=[]):
                self.assertIn("waiting", reaper.decide(s, CFG, NOW0))
        self.assertEqual(reaper.live_work(self.HANDOVER, NOW0), "open-pr-named")

    def test_a_done_line_with_nothing_left_still_would_close(self):
        soft = ["claim-unknown"]
        for text in ("SESSION-DONE: 無剩餘", "SESSION-DONE: none", "SESSION-DONE: remaining: none",
                     "Merged PR #6806.\nSESSION-DONE: nothing left",
                     "SESSION-DONE: shipped\ncheck-by 2026-10-26T08:00Z passed, closed"):  # a check-by already past
            with self.subTest(text):
                _, v = self.view(last_text=text, force_keep=soft)
                self.assertEqual(v["would_close"], "no claim, close line")

class SkippedAndApply(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "sessions").mkdir()
        self.cfgfile = self.tmp / "conf"
        self.cfgfile.write_text(f"APPLY=1\nREPORT={self.tmp / 'report.md'}\nREAPED_DIR={self.tmp / 'reaped'}\n"
                                f"IDLE_LIST_HOURS=0\nDISPATCH_FILE=\n")

    def write(self, fname, **d):
        (self.tmp / "sessions" / f"{fname}.json").write_text(json.dumps(d))

    def test_every_live_session_gather_does_not_return_is_listed_with_its_reason(self):
        table = {10: (1, "A", "claude"), 11: (1, "B", "claude"), 12: (1, "C", "claude"), 13: (1, "D", "claude")}
        self.write("a", kind="interactive", tmux="%1", pid=10, procStart="WRONG", sessionId="aaaaaaaa11", name="auth-audit")
        self.write("b", kind="background", pid=11, sessionId="bbbbbbbb22")
        self.write("c", kind="interactive", pid=12, procStart="C", sessionId="cccccccc33")
        self.write("d", kind="interactive", tmux="%4", pid=13, procStart="D", sessionId="dddddddd44")
        self.write("e", kind="interactive", tmux="%5", pid=99, procStart="E", sessionId="eeeeeeee55")
        with mock.patch.object(reaper, "SESSIONS_DIR", self.tmp / "sessions"), \
             mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "worktrees", return_value=[]), \
             mock.patch.object(reaper, "pane_state", return_value=None):
            self.assertEqual(reaper.gather(CFG, time.time()), [])
        got = {label.split("pid=")[1]: (why, live) for label, why, live in reaper.SKIPPED}
        self.assertEqual(got, {"10": ("procstart-mismatch", True), "11": ("kind:background", True),
                               "12": ("no-tmux-field", True), "13": ("pane-missing:%4", True), "99": ("pid-gone", False)})
        self.assertIn("auth-audit", [l for l, _, _ in reaper.SKIPPED][0])

    def test_the_report_lists_skipped_live_sessions_and_counts_dead_files(self):
        reaper.SKIPPED[:] = [("auth-audit tmux=%1 sid=aaaaaaaa pid=10", "procstart-mismatch", True),
                             ("old sid=zz pid=99", "pid-gone", False)]
        with mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "gather", return_value=[]), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), \
             mock.patch.object(reaper, "alert"):
            reaper.main(["--config", str(self.cfgfile)])
        report = (self.tmp / "report.md").read_text()
        self.assertIn("- auth-audit tmux=%1 sid=aaaaaaaa pid=10: procstart-mismatch", report)
        self.assertNotIn("old sid=zz", report)
        self.assertIn("(1 session files with no live process not listed)", report)

    def test_apply_reports_would_close_and_closes_nothing(self):
        s = session(pid=5, start="S", file="f", status_at=1, cwd="/w", pane="%1", session_id="$1", descendants=0, fg=True,
                    last_text="Authorization fix merged. No open scope: the reaper can close this session.", name="sec-p1", tmux="sec-p1",
                    sid="abcdef0123", sub_active=0, screen_tail="")
        boom = AssertionError("closed a would-close session")
        with mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "gather", return_value=[s]), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "reap", side_effect=boom) as reap, \
             mock.patch.object(reaper, "tmux", side_effect=boom), mock.patch.object(reaper, "write_record", side_effect=boom), \
             mock.patch.object(reaper, "alert") as alert:
            rc = reaper.main(["--config", str(self.cfgfile), "--apply"])
        self.assertEqual(rc, 0)
        reap.assert_not_called()
        alert.assert_not_called()
        row = [l for l in (self.tmp / "report.md").read_text().splitlines() if l.startswith("| sec-p1")][0]
        self.assertIn("| would-close |", row)
        self.assertIn("would-close: no claim, close line", row)
        self.assertEqual(reaper.decide(s, CFG, NOW0), ["waiting", "claim-unknown"])  # decide() itself still keeps it



class NoClaimDone(unittest.TestCase):
    """stima-api #7079: the claim-less inbox DONE path (NOCLAIM_DONE, EL-T24) is gone. A claim-less session is judged
    by its own evidence only: its `SESSION-DONE:` line."""
    NOW = reaper.calendar.timegm((2026, 10, 25, 14, 0, 0, 0, 0, 0))  # 22:00 TPE
    PROMPT = reaper.calendar.timegm((2026, 10, 25, 11, 30, 0, 0, 0, 0))  # 19:30 TPE

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.inbox = Path(d) / "neo-inbox.md"
        self.inbox.write_text("# inbox\n\nbody\n## K1 DONE · 2026-10-25 20:00 TPE · dispatch\n\ntext\n")
        self.wt = []
        self.briefs = {}

    def test_the_inbox_path_and_its_settings_are_gone(self):
        self.assertFalse(hasattr(reaper, "noclaim_done"))
        self.assertNotIn("NOCLAIM_DONE", reaper.DEFAULTS)
        self.assertNotIn("NOCLAIM_DONE", reaper.SHADOW_SOURCES)
        self.assertEqual(reaper.SHADOW_SOURCES, ("STATE_DONE", "ORACLE_NOT_MINE", "DONE_GRACE", "DONE_RELEASE", "BARE_TMUX", "BG_STOP",
                                                 "BG_IDLE_WORKING"))

    def test_a_done_inbox_header_does_not_close_a_claim_less_session_and_nothing_reads_it(self):
        real_open = open

        def guarded(path, *a, **k):
            if "neo-inbox" in str(path):
                raise AssertionError(f"read the inbox {path}")
            return real_open(path, *a, **k)
        s = session(name="dispatch", tmux="dispatch", last_text="Reported the result to the inbox.", claims=[],
                    owned=[], cwd="/w/primary", descendants=0, prompt_at=self.PROMPT)
        cfg = dict(CFG, DONE_INBOX=str(self.inbox), DONE_INBOX_SHADOW=str(self.inbox), NOCLAIM_DONE="apply")
        with mock.patch("builtins.open", side_effect=guarded), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_brief", return_value=None):
            keep = reaper.decide(s, cfg, self.NOW)
        self.assertEqual(keep, ["claim-unknown"])
        self.assertNotIn("noclaim_done", s)
        self.assertNotIn("noclaim_done_shadow", s)
        line = reaper.report_line(dict(s, pid=1, claim_why="no-worktree"), keep, "keep")
        self.assertNotIn("inbox", line)

    def test_a_claim_less_session_the_state_calls_done_is_not_released_by_it(self):
        """The inbox DONE header was the claim-less release; without it the session's own `SESSION-DONE:` line (read by
        decide() before the state) is the only one."""
        state = {"state": "DONE", "claims": [], "reasons": []}
        for mode in ("shadow", "apply"):
            with self.subTest(mode):
                s = session(name="dispatch", tmux="dispatch", last_text="Reported the result.", claims=[], owned=[],
                            cwd="/w/primary", descendants=0, prompt_at=self.PROMPT, state=state)
                with mock.patch.object(reaper, "worktree_state", return_value=[]), \
                     mock.patch.object(reaper, "oracle_brief", return_value=None):
                    keep = reaper.decide(s, dict(CFG, STATE_DONE=mode), self.NOW)
                self.assertEqual(keep, ["claim-unknown"])
                self.assertEqual(s.get("state_held"), "no-claim")
                self.assertNotIn("state_shadow", s)
                self.assertNotIn("state_close", s)

    def test_a_sweep_with_the_old_settings_closes_nothing_and_writes_no_events_log(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        s = session(pid=5, start="S", file="f", status_at=1, cwd="/w", pane="%1", session_id="$1", descendants=0,
                    fg=True, last_text="Reported.", name="dispatch", tmux="dispatch", sid="abcdef0123", sub_active=0,
                    screen_tail="", prompt_at=self.PROMPT, claim_why="no-worktree")
        events = tmp / "ops-dispatch" / "events.log"
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=1\nDONE_INBOX={self.inbox}\nDONE_INBOX_SHADOW={self.inbox}\nNOCLAIM_DONE=apply\n"
                           f"NUDGE_EVENTS={events}\nNUDGE_STATE={tmp / 'nudged.json'}\nRELAY_DIR={tmp / 'relay'}\n"
                           f"IDLE_LIST_INBOX={tmp / 'idle-inbox.md'}\n"
                           f"REPORT={tmp / 'report.md'}\nREAPED_DIR={tmp / 'reaped'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\n")
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "gather", return_value=[dict(s)]), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "time") as fake_time, \
             mock.patch.object(reaper, "reap", return_value=("reaped", [])) as reap, \
             mock.patch.object(reaper, "alert"):
            fake_time.time.return_value = self.NOW
            fake_time.monotonic.side_effect = time.monotonic
            fake_time.strftime.side_effect = time.strftime
            fake_time.localtime.side_effect = time.localtime
            reaper.main(["--config", str(cfgfile)])
        self.assertFalse(reap.called)
        row = [l for l in (tmp / "report.md").read_text().splitlines() if l.startswith("| dispatch")][0]
        self.assertIn("claim-unknown(no-worktree)", row)
        self.assertNotIn("inbox", row)
        for path in (events, tmp / "nudged.json", tmp / "idle-inbox.md", tmp / "relay"):
            self.assertFalse(path.exists(), path)
        self.assertFalse(any("handoffs" in str(p) for p in tmp.rglob("*")))


class ClaimWhy(unittest.TestCase):
    def test_each_reason(self):
        wt = lambda name, branch: {"path": Path("/w") / name, "branch": branch}
        self.assertEqual(reaper.claim_why([], []), "no-worktree")
        self.assertEqual(reaper.claim_why([wt("a", "feat/t24-x"), wt("b", "chore/sync")], ["", ""]),
                         "no-issue-branch:a,b")
        self.assertEqual(reaper.claim_why([wt("a", "fix/6655-x")], [""]), "no-github-remote")

    def test_the_report_names_the_reason_and_keeps_the_keep_reason(self):
        s = session(pid=1, descendants=0, claim_why="no-worktree")
        line = reaper.report_line(s, ["waiting", "claim-unknown"], "keep")
        self.assertIn("| keep | waiting, claim-unknown(no-worktree) |", line)
        self.assertIn("claim-unknown", reaper.decide(session(last_text="all good"), CFG))


class NeverKill(unittest.TestCase):
    TABLE = {1: (0, "x", "launchd"), 50: (1, "x", "tmux"), 100: (50, "x", "-zsh"), 10: (100, "A", "claude"),
             11: (10, "B", "node mcp"), 12: (11, "C", "sleep"), 13: (100, "D", "tail -f"), 60: (50, "x", "-zsh")}

    def test_pids_come_from_the_environment_else_the_config(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CC_NEVER_KILL_PIDS", None)
            self.assertEqual(reaper.never_kill_pids(CFG), {70987, 4565})
            self.assertEqual(reaper.never_kill_pids(dict(CFG, CC_NEVER_KILL_PIDS="7, 8 x9")), {7, 8})
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "12"}):
            self.assertEqual(reaper.never_kill_pids(CFG), {12})
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": ""}):
            self.assertEqual(reaper.never_kill_pids(CFG), set())
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "7;8 \u00b2 9"}), redirect_stderr(err):
            self.assertEqual(reaper.never_kill_pids(CFG), {9})  # no ValueError on a non-ASCII digit
        self.assertIn("not a pid, ignored: 7;8 \u00b2", err.getvalue())

    def test_the_tree_is_the_pane_and_everything_below_it_never_the_server_or_another_pane(self):
        tree = reaper.session_tree(self.TABLE, 100, 10)
        self.assertEqual(tree, {100, 10, 11, 12, 13})
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "12 60 50"}):
            self.assertEqual(reaper.never_kill_hit(self.TABLE, 100, 10, CFG), [12])

    def gathered(self, pids):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        (tmp / "sessions" / "a.json").write_text(json.dumps(dict(
            kind="interactive", tmux="%1", pid=10, procStart="A", sessionId="sid-1", name="dispatch", status="idle",
            statusUpdatedAt=(time.time() - 7200) * 1000, cwd="/w/primary")))
        state = {"session": "dispatch", "session_id": "$1", "pane_pid": 100, "cx": 2, "cy": 0, "alone": True,
                 "screen": "❯ "}
        with mock.patch.object(reaper, "SESSIONS_DIR", tmp / "sessions"), \
             mock.patch.object(reaper, "ps_table", return_value=self.TABLE), \
             mock.patch.object(reaper, "worktrees", return_value=[]), \
             mock.patch.object(reaper, "pane_state", return_value=state), \
             mock.patch.object(reaper, "foreground", return_value=True), \
             mock.patch.object(reaper, "transcript_path", return_value=None), \
             mock.patch.object(reaper, "subagent_activity", return_value=0), \
             mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": pids}):
            return reaper.gather(CFG, time.time())[0]

    def test_gather_tells_each_session_what_only_its_peers_claim(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        for sid in ("sid-1", "sid-2"):
            (tmp / "sessions" / f"{sid}.json").write_text(json.dumps(dict(
                kind="interactive", tmux="%1", pid=10, procStart="A", sessionId=sid, name=sid, status="idle",
                statusUpdatedAt=(time.time() - 7200) * 1000, cwd="/w/primary")))
        wt = dict(path=Path("/w/5449"), branch="claude/5449-router-split", repo="/r", marker="sid-2")
        state = {"session": "s", "session_id": "$1", "pane_pid": 100, "cx": 2, "cy": 0, "alone": True, "screen": "❯ "}
        with mock.patch.object(reaper, "SESSIONS_DIR", tmp / "sessions"), \
             mock.patch.object(reaper, "ps_table", return_value=self.TABLE), \
             mock.patch.object(reaper, "worktrees", return_value=[wt]), \
             mock.patch.object(reaper, "gh_repo", return_value=REPO), \
             mock.patch.object(reaper, "pane_state", return_value=state), \
             mock.patch.object(reaper, "foreground", return_value=True), \
             mock.patch.object(reaper, "transcript_path", return_value=None), \
             mock.patch.object(reaper, "subagent_activity", return_value=0):
            found = {s["sid"]: s for s in reaper.gather(CFG, time.time())}
        self.assertEqual(found["sid-1"]["other_claims"], {(REPO, "5449")})
        self.assertEqual(found["sid-2"]["other_claims"], set())

    def test_gather_names_the_never_kill_pid_and_the_missing_claim_and_decide_keeps_it(self):
        s = self.gathered("12")
        self.assertEqual((s["never_kill"], s["claim_why"]), ([12], "no-worktree"))
        s["last_text"] = "SESSION-DONE: shipped"  # done, idle, clean: only the never-kill pid keeps it
        with mock.patch.object(reaper, "worktree_state", return_value=[]):
            keep = reaper.decide(s, CFG)
        self.assertEqual(keep, ["never-kill:12"])
        self.assertEqual(reaper.shadow_verdict(s, CFG, keep, time.time())["would_close"], "")
        s = self.gathered("60 50")  # another pane, the tmux server: not this session's tree
        self.assertEqual(s["never_kill"], [])

    def reap(self, pids):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        f = d / "1.json"
        f.write_text(json.dumps({"status": "idle", "statusUpdatedAt": 1000}))
        s = {"file": str(f), "status_at": 1000, "pid": 10, "start": "A", "pane": "%1", "name": "dispatch"}
        state = {"session": "dispatch", "session_id": "$1", "pane_pid": 100, "cx": 2, "cy": 0, "alone": True,
                 "screen": "❯ "}
        with mock.patch.object(reaper, "ps_table", return_value=self.TABLE), \
             mock.patch.object(reaper, "foreground", return_value=True), \
             mock.patch.object(reaper, "pane_state", return_value=state), \
             mock.patch.object(reaper, "write_record", side_effect=AssertionError("record written")), \
             mock.patch.object(reaper, "tmux", side_effect=AssertionError("typed into the pane")) as tmux, \
             mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": pids}):
            return reaper.reap(s, CFG, 0), tmux

    def test_reap_rechecks_and_never_types_into_a_pane_holding_a_never_kill_pid(self):
        (outcome, tmux) = self.reap("13")
        self.assertEqual(outcome, ("skipped:never-kill", []))
        tmux.assert_not_called()

    def test_recovery_leaves_a_pane_holding_a_never_kill_pid_open(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        cfg = dict(CFG, REAPED_DIR=str(d / "reaped"), CLOSED_LOG=str(d / "closed.md"))
        rec = reaper.write_record({"tmux": "work", "name": "work", "sid": "sid-1", "cwd": "/w", "claims": [],
                                   "owned": [], "last_text": "SESSION-DONE: x", "pid": 4242, "start": "t0",
                                   "pane": "%9", "session_id": "$3"}, cfg, 0, "exiting")
        table = {1: (0, "x", "launchd"), 500: (1, "x", "-zsh"), 501: (500, "x", "caffeinate")}
        with mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "pane_exists", return_value=True), \
             mock.patch.object(reaper, "pane_state", return_value={"session": "work", "session_id": "$3",
                                                                   "alone": True, "pane_pid": 500}), \
             mock.patch.object(reaper, "tmux") as tmux, mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "501"}):
            reaper.recover_exiting(cfg, 0)
        tmux.assert_not_called()
        self.assertEqual(json.loads(rec.read_text())["status"], "aborted:never-kill")


class BackgroundAttached(unittest.TestCase):
    """#6840: exercise gather -> decide -> report in a disposable, fully mocked sweep."""
    SID = "e1284bef-1234-5678-9012-123456789abc"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.sessions = self.tmp / "sessions"
        self.sessions.mkdir()
        self.now = time.time()
        self.record = dict(kind="bg", pid=11, procStart="B", sessionId=self.SID, name="audit",
                           cwd=str(self.tmp), status="idle", statusUpdatedAt=(self.now - 7200) * 1000)
        self.file = self.sessions / "11.json"
        self.file.write_text(json.dumps(self.record))
        self.table = {11: (1, "B", "claude --bg"), 20: (1, "P", "-zsh"),
                      21: (20, "A", f"claude attach {self.SID}")}
        self.state = dict(session="audit-pane", session_id="$1", pane_pid=20, cx=2, cy=0,
                          alone=True, screen="❯ ")
        self.cfg = dict(CFG, APPLY="1", PROTECT="", REPORT=str(self.tmp / "report.md"),
                        DONE_GRACE="apply", CC_NEVER_KILL_PIDS="")
        self.panes = (0, "%1\n")

    def mocked(self):
        stack = ExitStack()
        for name, value in {"HOME": self.tmp, "SESSIONS_DIR": self.sessions}.items():
            stack.enter_context(mock.patch.object(reaper, name, value))
        for name, value in {"ps_table": self.table, "worktrees": [], "pane_state": self.state,
                            "foreground": True, "vim_mode": False, "subagent_activity": False,
                            "transcript_path": None, "transcript_facts": dict(last_text="SESSION-DONE: nothing left",
                            loop=False, crons=0, asking=False), "worktree_state": [],
                            "recover_exiting": [], "load_config": self.cfg}.items():
            stack.enter_context(mock.patch.object(reaper, name, return_value=value))
        stack.enter_context(mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": ""}))
        def tmux(*args):
            self.assertEqual(args, ("list-panes", "-a", "-F", "#{pane_id}"))
            return self.panes
        stack.enter_context(mock.patch.object(reaper, "tmux", side_effect=tmux))
        stack.enter_context(mock.patch.object(reaper, "write_record", side_effect=AssertionError("wrote reap record")))
        return stack

    def test_attach_worker_is_gathered_classified_and_kept_under_apply(self):
        with self.mocked(), mock.patch.object(reaper, "reap", side_effect=AssertionError("called reap")) as reap:
            gathered = reaper.gather(self.cfg, self.now)
            self.assertEqual(len(gathered), 1)
            s = gathered[0]
            self.assertEqual((s["kind"], s["pid"], s["attach_pid"], s["pane"], s["tmux"]),
                             ("bg", 11, 21, "%1", "audit-pane"))
            reaper.foreground.assert_called_with(21)
            self.assertEqual(reaper.decide(s, self.cfg, self.now), ["kind:bg"])
            self.assertEqual(reaper.SKIPPED, [])
            self.assertEqual(reaper.main(["--config", "unused", "--apply"]), 0)
            reap.assert_not_called()
        report = (self.tmp / "report.md").read_text()
        self.assertIn("| audit-pane | `e1284bef` | idle 120m | - | keep | kind:bg |", report)
        self.assertNotIn("would-close", report)

    def marker_fixture(self, apply):
        self.cfg.update(APPLY="1" if apply else "0", SCRATCH_ROOT=str(self.tmp / "scratch"),
                        JOBS_DIR=str(self.tmp / "jobs"))
        pad, job = self.tmp / "scratch" / "proj" / self.SID, self.tmp / "jobs" / self.SID[:8]
        pad.mkdir(parents=True)
        job.mkdir(parents=True)
        return pad, job

    def test_an_apply_sweep_marks_a_done_sessions_scratchpad_and_job_dir(self):
        pad, job = self.marker_fixture(apply=True)
        facts = dict(last_text="SESSION-DONE: nothing left", loop=False, crons=0, asking=False,
                     text_at=self.now - 100, prompt_at=self.now - 200)
        with self.mocked(), mock.patch.object(reaper, "transcript_facts", return_value=facts):
            self.assertEqual(reaper.main(["--config", "unused"]), 0)
        for d in (pad, job):
            self.assertRegex((d / "claude-task-done").read_text(),
                             rf"\Asession={self.SID}\nat=\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n\Z")

    def test_a_report_only_sweep_marks_nothing(self):
        pad, job = self.marker_fixture(apply=False)
        facts = dict(last_text="SESSION-DONE: nothing left", loop=False, crons=0, asking=False,
                     text_at=self.now - 100, prompt_at=self.now - 200)
        with self.mocked(), mock.patch.object(reaper, "transcript_facts", return_value=facts):
            self.assertEqual(reaper.main(["--config", "unused"]), 0)
        self.assertFalse((pad / "claude-task-done").exists())
        self.assertFalse((job / "claude-task-done").exists())

    def test_existing_work_gates_are_still_classified(self):
        with self.mocked(), mock.patch.object(reaper, "transcript_facts", return_value=dict(
                last_text="SESSION-DONE: nothing left", loop=True, crons=0, asking=True)):
            s = reaper.gather(self.cfg, self.now)[0]
            self.assertEqual(reaper.decide(s, self.cfg, self.now), ["kind:bg", "loop-pending", "waiting"])

    def test_unique_prefix_and_versioned_cli_are_supported(self):
        self.table[21] = (20, "A", "/Users/test/.local/share/claude/versions/2.1.293 attach e1284bef")
        with self.mocked():
            self.assertEqual(len(reaper.gather(self.cfg, self.now)), 1)

    def test_invalid_or_ambiguous_attachment_stays_unjudged(self):
        for command in ("echo claude attach " + self.SID, "claude attach different",
                        "claude attach e128", "claude --resume " + self.SID, "claude attach " + self.SID + "extra"):
            with self.subTest(command=command):
                self.table[21] = (20, "A", command)
                with self.mocked():
                    self.assertEqual(reaper.gather(self.cfg, self.now), [])
        self.table[21] = (20, "A", "claude attach e1284bef")
        (self.sessions / "other.json").write_text(json.dumps(dict(self.record, sessionId="e1284bef-another", pid=12)))
        with self.mocked():
            self.assertEqual(reaper.gather(self.cfg, self.now), [])

    def test_missing_or_multiple_panes_and_stale_process_are_unjudged(self):
        for panes in ((1, ""), (0, ""), (0, "%1\n%2\n")):
            self.panes = panes
            with self.mocked():
                self.assertEqual(reaper.gather(self.cfg, self.now), [])
        self.panes = (0, "%1\n")
        for table in ({**self.table, 11: (1, "RECYCLED", "claude --bg")},
                      {**self.table, 21: (99, "A", "claude attach " + self.SID)}):
            with self.mocked(), mock.patch.object(reaper, "ps_table", return_value=table):
                self.assertEqual(reaper.gather(self.cfg, self.now), [])

    def test_reap_independently_refuses_bg_before_any_side_effect(self):
        with self.mocked(), mock.patch.object(reaper, "ps_table", side_effect=AssertionError("read processes")):
            self.assertEqual(reaper.reap(dict(kind="bg"), self.cfg, self.now), ("skipped:kind:bg", []))
            # Also protect against a session file that changed kind since gather.
            s = session(file=str(self.file), status_at=self.record["statusUpdatedAt"])
            self.assertEqual(reaper.reap(s, self.cfg, self.now), ("skipped:kind:bg", []))


class Unjudged(unittest.TestCase):
    def test_background_and_pane_missing_sessions_are_unjudged_rows_with_idle_minutes(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        now = time.time()
        for fname, d in (("a", dict(kind="bg", pid=11, procStart="B", sessionId="bbbbbbbb22", name="auth-audit",
                                    status="idle", statusUpdatedAt=(now - 1800) * 1000)),
                         ("b", dict(kind="interactive", tmux="ci-2:@309.%309", pid=12, procStart="C",
                                    sessionId="cccccccc33", name="ci-2", status="busy")),
                         ("c", dict(kind="bg", pid=99, sessionId="dddddddd44", name="gone"))):
            (tmp / "sessions" / f"{fname}.json").write_text(json.dumps(d))
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=1\nREPORT={tmp / 'report.md'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\n")
        table = {11: (1, "B", "claude"), 12: (1, "C", "claude")}
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "SESSIONS_DIR", tmp / "sessions"), \
             mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "worktrees", return_value=[]), \
             mock.patch.object(reaper, "pane_state", return_value=None), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), \
             mock.patch.object(reaper, "reap", side_effect=AssertionError("acted on an unjudged session")), \
             mock.patch.object(reaper, "tmux", side_effect=AssertionError("touched tmux")), \
             mock.patch.object(reaper, "alert"):
            self.assertEqual(reaper.main(["--config", str(cfgfile)]), 0)
        report = (tmp / "report.md").read_text()
        self.assertIn("| auth-audit | `bbbbbbbb` | idle 30m | - | unjudged | kind:bg | - | - | pid 11; never acted on |", report)
        self.assertIn("| ci-2 | `cccccccc` | busy ?m | - | unjudged | pane-missing:%309 |", report)
        self.assertIn("- auth-audit sid=bbbbbbbb pid=11: kind:bg (unjudged, idle 30m)", report)
        self.assertNotIn("gone", report)

    def test_a_background_row_says_why_the_session_is_kept_or_that_it_is_a_stop_candidate(self):
        # stima-api#14014: the report said `kind:bg` for every background session, so nobody saw why one stayed
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        now = time.time()
        workers = {}
        for short, pid, name, flight in (("bbbbbbbb", 11, "loop #50", {"tasks": 1, "queued": 0}),
                                         ("cccccccc", 12, "loop #51", {"tasks": 0, "queued": 0}),
                                         ("dddddddd", 13, "notes", {"tasks": 0, "queued": 0})):
            sid = f"{short}-0000-sid"
            (tmp / "sessions" / f"{pid}.json").write_text(json.dumps(dict(
                kind="bg", pid=pid, procStart=f"S{pid}", sessionId=sid, name=name, status="idle",
                statusUpdatedAt=(now - 1800) * 1000)))
            workers[short] = {"pid": pid, "procStart": f"S{pid}", "sessionId": sid}
            (tmp / "jobs" / short).mkdir(parents=True)
            (tmp / "jobs" / short / "state.json").write_text(json.dumps(
                {"name": name, "state": "done", "tempo": "idle", "inFlight": flight}))
        (tmp / "roster.json").write_text(json.dumps({"proto": 1, "workers": workers}))
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=1\nREPORT={tmp / 'report.md'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\n"
                           f"JOBS_DIR={tmp / 'jobs'}\nBG_STOP=shadow\n")
        table = {pid: (1, f"S{pid}", "claude") for pid in (11, 12, 13)}
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "SESSIONS_DIR", tmp / "sessions"), \
             mock.patch.object(reaper, "ROSTER", tmp / "roster.json"), \
             mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "worktrees", return_value=[]), \
             mock.patch.object(reaper, "pane_state", return_value=None), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), \
             mock.patch.object(reaper, "reap", side_effect=AssertionError("acted on an unjudged session")), \
             mock.patch.object(reaper, "tmux", side_effect=AssertionError("touched tmux")), \
             mock.patch.object(reaper, "run", side_effect=AssertionError("ran a command")), \
             mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": ""}), \
             mock.patch.object(reaper, "alert"):
            self.assertEqual(reaper.main(["--config", str(cfgfile)]), 0)
        report = (tmp / "report.md").read_text()
        self.assertIn("| loop #50 | `bbbbbbbb` | idle 30m | - | unjudged | kind:bg: kept, in-flight:tasks | - | - | "
                      "pid 11; never acted on |", report)
        self.assertIn("| loop #51 | `cccccccc` | idle 30m | - | unjudged | kind:bg: stop candidate, state done |", report)
        self.assertIn("| notes | `dddddddd` | idle 30m | - | unjudged | kind:bg: kept, not-allowlisted |", report)
        self.assertIn("- loop #50 sid=bbbbbbbb pid=11: kind:bg: kept, in-flight:tasks (unjudged, idle 30m)", report)


class DoneMarker(unittest.TestCase):
    """stima-api#7106: write_done_markers() marks what reclaim-byproducts.sh may reap once nothing holds it."""
    SID = "0123abcd-1111-2222-3333-444455556666"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.now = time.time()
        self.cfg = dict(CFG, SCRATCH_ROOT=str(self.tmp / "scratch"), JOBS_DIR=str(self.tmp / "jobs"))
        self.pads = [self.tmp / "scratch" / p / self.SID for p in ("proj-a", "proj-b")]
        self.job = self.tmp / "jobs" / self.SID[:8]
        for d in (*self.pads, self.job):
            d.mkdir(parents=True)

    def s(self, **kw):
        return session(**dict(dict(sid=self.SID, text_at=self.now - 60, prompt_at=self.now - 120), **kw))

    def marks(self):
        return sorted(str(p) for p in self.tmp.rglob("claude-task-done"))

    def test_a_done_reply_after_the_last_prompt_marks_every_scratchpad_and_the_job(self):
        out = reaper.write_done_markers(self.cfg, [self.s()], self.now)
        want = sorted(str(d / "claude-task-done") for d in (*self.pads, self.job))
        self.assertEqual(sorted(out), want)
        self.assertEqual(self.marks(), want)
        self.assertTrue(self.job.joinpath("claude-task-done").read_text().startswith(f"session={self.SID}\nat="))

    def test_a_prompt_after_the_done_reply_marks_nothing(self):
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(prompt_at=self.now - 10)], self.now), [])
        self.assertEqual(self.marks(), [])

    def test_a_reply_without_a_done_line_marks_nothing(self):
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(last_text="pushed, CI running")], self.now), [])

    def test_only_a_reply_that_ends_on_a_bare_done_line_marks(self):
        # stima-api#7106 review P2-1: a reply that quotes, fences or explains the line is not a done reply.
        not_done = [
            "- `SESSION-DONE: <what is left>` goes last only when nothing is left\nNext I will run the suite\nthen push",
            "The format is:\n```\nSESSION-DONE: nothing left\n```",
            "> SESSION-DONE: nothing left\nThat was the peer's line; I am continuing",
            "SESSION-DONE: nothing left\nActually one more thing.\nRunning the suite again.\nThen the report.",
            # review r2 P3-A: the line must be the LAST non-blank line, not one of the last three.
            "SESSION-DONE: nothing left\nActually, one more thing.",
            "Peer wrote:\nSESSION-DONE: nothing left\nI am continuing with the suite.\nRunning it now.",
            "Tests pass.\nSESSION-DONE: nothing left\n\nOne more line.",
            "The format is:\n~~~\nSESSION-DONE: nothing left\n~~~",
            "The format is:\n~~~\nSESSION-DONE: nothing left",
            "The format is:\n\n    SESSION-DONE: nothing left",
            "The format is:\n\n\tSESSION-DONE: nothing left",
        ]
        for text in not_done:
            with self.subTest(text=text):
                self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(last_text=text)], self.now), [])
                self.assertEqual(self.marks(), [])
        out = reaper.write_done_markers(self.cfg, [self.s(last_text="Tests pass.\n\nSESSION-DONE: nothing left")],
                                        self.now)
        self.assertEqual(len(out), 3)

    def test_a_done_line_followed_by_a_compact_line_is_not_done_and_marks_nothing(self):
        text = "Tests pass.\nSESSION-DONE: nothing left\n\n`/compact PR #7106 merged abc`"
        self.assertFalse(reaper.said_done(self.s(last_text=text)))
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(last_text=text)], self.now), [])
        self.assertEqual(self.marks(), [])

    def test_a_tool_call_after_the_text_marks_nothing(self):
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(text_at=0, prompt_at=0)], self.now), [])

    def test_off_marks_nothing(self):
        cfg = dict(self.cfg, DONE_MARKER="off")
        self.assertEqual(reaper.write_done_markers(cfg, [self.s()], self.now), [])

    def test_a_session_id_that_is_not_one_marks_nothing(self):
        bad = self.tmp / "scratch" / "proj-a" / "*"
        bad.mkdir()
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s(sid="*")], self.now), [])

    def test_a_linked_session_directory_is_never_marked_and_is_logged(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        shutil.rmtree(self.pads[0])
        self.pads[0].symlink_to(elsewhere)
        skipped = []
        out = reaper.write_done_markers(self.cfg, [self.s()], self.now, skipped)
        self.assertFalse((elsewhere / "claude-task-done").exists())
        self.assertNotIn(str(self.pads[0] / "claude-task-done"), out)
        self.assertIn(str(self.pads[1] / "claude-task-done"), out)
        self.assertEqual(skipped, [f"{self.pads[0]}: a link, not a directory or not this user's; not marked"])

    def test_a_link_at_the_marker_path_leaves_its_target_untouched_and_is_logged(self):
        target = self.tmp / "victim"
        target.write_text("precious\n")
        old = self.now - 7200
        os.utime(target, (old, old))  # older than the reply, so a path-based write would rewrite it
        (self.pads[0] / "claude-task-done").symlink_to(target)
        skipped = []
        out = reaper.write_done_markers(self.cfg, [self.s()], self.now, skipped)
        self.assertEqual(target.read_text(), "precious\n")
        self.assertTrue((self.pads[0] / "claude-task-done").is_symlink())
        self.assertNotIn(str(self.pads[0] / "claude-task-done"), out)
        self.assertEqual(len(skipped), 1)
        self.assertTrue(skipped[0].startswith(f"{self.pads[0]}/claude-task-done: not written ("), skipped)

    def test_a_link_swapped_in_after_the_read_is_not_followed_by_the_write(self):
        target = self.tmp / "victim"
        target.write_text("precious\n")
        real_open = os.open
        def racing_open(path, flags, *a, **k):
            # The read finds no marker; a link appears before the write.
            if path == "claude-task-done" and not flags & os.O_WRONLY:
                os.symlink(target, self.pads[0] / "claude-task-done")
                raise FileNotFoundError(2, "No such file or directory")
            return real_open(path, flags, *a, **k)
        skipped = []
        with mock.patch.object(reaper.os, "open", side_effect=racing_open):
            reaper.write_done_markers(self.cfg, [self.s()], self.now, skipped)
        self.assertEqual(target.read_text(), "precious\n")
        self.assertTrue(any(x.startswith(f"{self.pads[0]}/claude-task-done: not written (") for x in skipped), skipped)

    def test_a_linked_root_marks_nothing_under_it_and_is_logged(self):
        real = self.tmp / "real-scratch"
        (self.tmp / "scratch").rename(real)
        (self.tmp / "scratch").symlink_to(real)
        skipped = []
        out = reaper.write_done_markers(self.cfg, [self.s()], self.now, skipped)
        self.assertEqual(list(real.rglob("claude-task-done")), [])
        self.assertEqual(out, [str(self.job / "claude-task-done")])
        self.assertIn(f"{self.tmp / 'scratch'}: a link, not a directory or not this user's; nothing marked under it",
                      skipped)

    def test_a_root_owned_by_someone_else_marks_nothing_under_it(self):
        real_fstat = os.fstat
        root = str(self.tmp / "scratch")
        root_ino = os.lstat(root).st_ino
        def fstat(fd):
            st = real_fstat(fd)
            if st.st_ino == root_ino:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1) + tuple(st)[5:])
            return st
        skipped = []
        with mock.patch.object(reaper.os, "fstat", side_effect=fstat):
            out = reaper.write_done_markers(self.cfg, [self.s()], self.now, skipped)
        self.assertEqual(out, [str(self.job / "claude-task-done")])
        self.assertEqual([p for p in self.marks() if "/scratch/" in p], [])
        self.assertTrue(any(x.startswith(f"{root}: ") for x in skipped), skipped)

    def test_no_directory_is_created(self):
        shutil.rmtree(self.tmp / "jobs")
        reaper.write_done_markers(self.cfg, [self.s()], self.now)
        self.assertFalse((self.tmp / "jobs").exists())

    def test_a_marker_newer_than_the_reply_is_kept_and_an_older_one_rewritten(self):
        reaper.write_done_markers(self.cfg, [self.s()], self.now - 30)
        m = self.job / "claude-task-done"
        first = m.read_text()
        self.assertEqual(reaper.write_done_markers(self.cfg, [self.s()], self.now), [])
        self.assertEqual(m.read_text(), first)
        # The session said done again, later: the marker moves with it.
        os.utime(m, (self.now - 3600, self.now - 3600))
        self.assertIn(str(m), reaper.write_done_markers(self.cfg, [self.s()], self.now))


class OracleReadsUnderLoad(FreshState):
    """stima-api#7904: an oracle run is spent only on a session a run can close, the cache outlives a run, and a
    session about to close is read fresh."""

    def setUp(self):
        super().setUp()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.cfg = dict(CFG, ORACLE_CACHE_DIR=d, ORACLE_ROOT=d, PREFETCH_WORKERS="1")

    def prefetch(self, sessions, brief, cfg=None):
        with mock.patch.object(reaper, "batch_issue_states"), mock.patch.object(reaper, "claim_time", return_value=None), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "checkby_state", return_value="CLEAR"), \
             mock.patch.object(reaper, "oracle_brief", side_effect=brief):
            reaper.prefetch(sessions, cfg or self.cfg, time.time())

    def test_prefetch_reads_no_brief_for_a_session_that_cannot_close(self):
        calls = []
        sessions = [session(sid="b", tmux="b", name="b", status="busy", idle_min=500, last_text="", claims=[(REPO, "1")]),
                    session(sid="s", tmux="s", name="s", status="shell", idle_min=500, last_text="", claims=[(REPO, "2")]),
                    session(sid="w", tmux="w", name="w", status="waiting", idle_min=500, last_text="", claims=[(REPO, "3")]),
                    session(sid="y", tmux="y", name="y", idle_min=20, last_text="", claims=[(REPO, "4")]),
                    session(sid="i", tmux="i", name="i", idle_min=90, last_text="", claims=[(REPO, "5")])]
        self.prefetch(sessions, lambda r, n, c, now: calls.append(n))
        self.assertEqual(calls, ["5"])

    def test_prefetch_keeps_the_read_the_waiting_keyword_label_needs(self):
        # decide() asks person_step() for a claim of a session whose text says "approval": prefetch still feeds it
        calls = []
        s = session(sid="b", tmux="b", name="b", status="busy", last_text="needs approval", claims=[(REPO, "1")])
        self.prefetch([s], lambda r, n, c, now: calls.append(n))
        self.assertEqual(calls, ["1"])

    def test_a_budget_that_allows_k_reads_reads_the_longest_idle_candidates(self):
        calls = []

        def brief(r, n, c, now):
            calls.append(n)
            if len(calls) == 2:
                reaper.RUN_START -= 100000  # PREFETCH_BUDGET is spent after the second read
        sessions = [session(sid=f"s{i}", tmux=f"t{i}", name=f"t{i}", idle_min=m, last_text="", claims=[(REPO, str(i))])
                    for i, m in enumerate([70, 400, 90, 250, 65])]
        sessions.append(session(sid="b", tmux="b", name="b", status="busy", idle_min=999, last_text="",
                                claims=[(REPO, "99")]))
        start = reaper.RUN_START
        self.addCleanup(setattr, reaper, "RUN_START", start)
        self.prefetch(sessions, brief)
        self.assertEqual(calls, ["1", "3"])  # 400 and 250 minutes idle; the busy session is never read

    def test_the_cache_serves_the_next_run_inside_the_ttl_and_not_past_it(self):
        self.assertEqual(reaper.DEFAULTS["ORACLE_CACHE_MINUTES"], "45")
        cfg = dict(self.cfg, ORACLE_CACHE_MINUTES=reaper.DEFAULTS["ORACLE_CACHE_MINUTES"])
        with mock.patch.object(reaper, "run", return_value=(0, ENDED)) as r:
            self.assertEqual(reaper.oracle_brief(REPO, "9", cfg, 1000), ENDED)
            reaper._brief_cache.clear()  # the next launchd run, 30 minutes on: a new process
            self.assertEqual(reaper.oracle_brief(REPO, "9", cfg, 1000 + 30 * 60), ENDED)
            self.assertEqual(r.call_count, 1)
            reaper._brief_cache.clear()
            reaper.oracle_brief(REPO, "9", cfg, 1000 + 45 * 60 + 1)
            self.assertEqual(r.call_count, 2)

    def closing(self, fresh):
        """An idle session whose one claim the cached brief says may end, and what the oracle answers now."""
        s = session(claims=[(REPO, "9")], last_text="all good", state={"state": "DONE", "claims": []})
        with mock.patch.object(reaper, "run", return_value=(0, ENDED)):
            reaper.oracle_brief(REPO, "9", self.cfg, time.time())  # a brief a run ago, still inside the TTL
        reaper._fresh_this_run.clear()  # ... so it was not read in this run
        with mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "checkby_state", return_value="CLEAR"), \
             mock.patch.object(reaper, "run", return_value=fresh) as run:
            keep = reaper.decide(s, self.cfg)
            self.assertEqual(keep, [])  # on the cached brief alone it closes
            return s, reaper.confirm_close(s, self.cfg, keep), run.call_count

    def test_a_session_about_to_close_is_read_fresh_and_closes_when_the_issue_is_unchanged(self):
        s, keep, reads = self.closing((0, ENDED))
        self.assertEqual((keep, reads), ([], 1))
        self.assertNotIn("brief_changed", s)

    def test_a_session_about_to_close_is_kept_when_the_issue_changed_since_the_cached_brief(self):
        s, keep, reads = self.closing((0, MINE))
        self.assertEqual(reads, 1)
        self.assertEqual(keep, ["owed-step:#9"])
        self.assertEqual(s["brief_changed"], ["9"])
        self.assertIn("fresh brief changed: #9", reaper.report_line(dict(s, pid=1, descendants=0, owned=[]), keep, "keep"))
        self.assertIsNone(s["state"])  # the state was judged on the old brief and releases nothing

    def test_an_oracle_that_cannot_answer_at_the_confirming_read_keeps_the_session(self):
        s, keep, reads = self.closing((1, ""))
        self.assertTrue(keep)
        self.assertEqual(s["brief_changed"], ["9"])

    def test_main_confirms_before_it_reaps_and_obeys_the_answer(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=0\nREPORT={tmp / 'report.md'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\n")
        extra = dict(pid=5, start="S", file="f", status_at=1, cwd="/w", pane="%1", session_id="$1", descendants=0,
                     fg=True, sub_active=0, screen_tail="")
        sessions = [session(tmux="idle", name="idle", idle_min=300, sid="i" * 10, **extra)]
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "gather", return_value=sessions), \
             mock.patch.object(reaper, "prefetch"), mock.patch.object(reaper, "decide", return_value=[]), \
             mock.patch.object(reaper, "confirm_close", return_value=["owed-step:#9"]) as confirm, \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), mock.patch.object(reaper, "alert"):
            reaper.main(["--config", str(cfgfile)])
        confirm.assert_called_once()
        row = [l for l in (tmp / "report.md").read_text().splitlines() if l.startswith("| idle ")][0]
        self.assertIn("| keep | owed-step:#9 |", row)

    def test_a_claimless_alarm_session_is_kept_when_a_named_issue_was_claimed_since_the_cached_brief(self):
        # DONE_GRACE=apply: a session ending on WAITING_UNTIL closes through the alarm branch, whose named-claim gate
        # reads the brief of an issue its text names (F2)
        cfg = dict(self.cfg, DONE_GRACE="apply", DONE_GRACE_MINUTES="5")
        s = session(claims=[], descendants=0, text_at=2, prompt_at=1, last_text="parked on #7050\nSESSION-STATE: WAITING_UNTIL=2999-01-01T00:00Z")
        with mock.patch.object(reaper, "run", return_value=(0, OTHER.replace("#9", "#7050"))):
            reaper.oracle_brief(REPO, "7050", cfg, time.time())  # a run ago: another session holds #7050
        reaper._fresh_this_run.clear()
        mine = MINE.replace("#9", "#7050")
        with mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "named_open_prs", return_value=[]), \
             mock.patch.object(reaper, "run", return_value=(0, mine)) as run:
            keep = reaper.decide(s, cfg)
            self.assertEqual(keep, [])  # on the cached brief alone the alarm closes
            keep = reaper.confirm_close(s, cfg, keep)
            self.assertEqual((keep, run.call_count), (["named-claim:#7050"], 1))
            self.assertEqual(s["brief_changed"], ["7050"])
            self.assertEqual(reaper.confirm_close(s, cfg, []), [])  # nothing changed the second time: taken as is
            self.assertEqual(run.call_count, 1)  # ... and no key is read twice in a run

    def test_a_key_read_in_this_run_is_not_read_again(self):
        s = session(claims=[(REPO, "9")])
        reaper._brief_cache[(REPO, "9")] = ENDED
        reaper._fresh_this_run.add((REPO, "9"))
        with mock.patch.object(reaper, "run", side_effect=AssertionError("a second read")):
            self.assertEqual(reaper.refresh_briefs(s, self.cfg, time.time()), [])

    def test_a_claimless_session_that_names_nothing_costs_no_read(self):
        with mock.patch.object(reaper, "run", side_effect=AssertionError("ran")):
            self.assertEqual(reaper.confirm_close(session(claims=[], last_text="done"), self.cfg, []), [])

    def run_main(self, confirm):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        cfgfile = tmp / "conf"
        cfgfile.write_text(f"APPLY=1\nREPORT={tmp / 'report.md'}\nIDLE_LIST_HOURS=0\nDISPATCH_FILE=\nDEAD_CLAIMS=off\n")
        extra = dict(pid=5, start="S", file="f", status_at=1, cwd="/w", pane="%1", session_id="$1", descendants=0,
                     fg=True, sub_active=0, screen_tail="")
        sessions = [session(tmux="idle", name="idle", idle_min=300, sid="i" * 10, **extra)]
        with mock.patch.object(reaper, "HOME", tmp), mock.patch.object(reaper, "gather", return_value=sessions), \
             mock.patch.object(reaper, "prefetch"), mock.patch.object(reaper, "decide", return_value=[]), \
             mock.patch.object(reaper, "confirm_close", **confirm), \
             mock.patch.object(reaper, "reap", return_value=("reaped", [])) as reap, \
             mock.patch.object(reaper, "write_done_markers", return_value=[]), \
             mock.patch.object(reaper, "recover_exiting", return_value=[]), mock.patch.object(reaper, "alert"):
            reaper.main(["--config", str(cfgfile), "--apply"])
        return reap, [l for l in (tmp / "report.md").read_text().splitlines() if l.startswith("| idle ")][0]

    def test_under_apply_a_confirmed_keep_is_never_reaped(self):
        reap, row = self.run_main({"return_value": ["owed-step:#9"]})
        reap.assert_not_called()
        self.assertIn("| keep | owed-step:#9 |", row)
        reap, row = self.run_main({"return_value": []})  # the control: an unchanged close does reap
        reap.assert_called_once()

    def test_under_apply_a_failing_confirmation_keeps_the_session_as_an_error(self):
        reap, row = self.run_main({"side_effect": OSError("boom")})
        reap.assert_not_called()
        self.assertIn("| error |", row)

    def test_a_kept_session_costs_no_confirming_read(self):
        with mock.patch.object(reaper, "run", side_effect=AssertionError("ran")):
            self.assertEqual(reaper.confirm_close(session(claims=[(REPO, "9")]), self.cfg, ["idle:5<60min"]),
                             ["idle:5<60min"])


class RetiredStallMark(unittest.TestCase):
    """stall-watch.py is retired and nothing writes a mark: a file in the old mark directory keeps nothing."""

    def test_a_stall_mark_file_keeps_nothing(self):
        import json
        import tempfile
        import time
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            (Path(d) / "sid-1.json").write_text(json.dumps(
                {"sid": "sid-1", "fingerprints": ["rate-limit"], "since": now, "updated": now}))
            cfg = dict(CFG, STALL_MARK_DIR=d)
            keep = reaper.decide(session(), cfg)
        self.assertFalse([k for k in keep if str(k).startswith("stalled:")], keep)
        self.assertNotIn("STALL_MARK_DIR", reaper.DEFAULTS)


# stima-api#11279's tests live in their own file; CI runs this one, so its test cases run here too.
_done_close = importlib.util.spec_from_file_location(
    "test_session_reaper_done_close", Path(__file__).resolve().parent / "test_session_reaper_done_close.py")
_done_close_mod = importlib.util.module_from_spec(_done_close)
_done_close.loader.exec_module(_done_close_mod)
globals().update({f"DoneClose{k}": v for k, v in vars(_done_close_mod).items()
                  if isinstance(v, type) and issubclass(v, unittest.TestCase) and v.__module__ == _done_close_mod.__name__})


if __name__ == "__main__":
    unittest.main()
