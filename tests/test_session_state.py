#!/usr/bin/env python3
"""session_state.py (stima-api #7061): one state per session from recorded pane, transcript and oracle samples, the
file readers act on, and how the reaper consumes it (shadow columns, the clean-round counter and its flip)."""

import gc
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reaper = load("session_reaper", ROOT / "shell" / "session-reaper.py")
ss = load("session_state", ROOT / "shell" / "session_state.py")
reaper.ROSTER = Path("/nonexistent/cc-reaper-test/roster.json")  # never the live daemon roster (stima-api#11279)
reaper.held_checkbys = lambda *a: []  # no GitHub search here; test_session_reaper_oracle_gate.py covers it
REAL = json.loads((ROOT / "tests" / "fixtures" / "delivery-state-briefs.json").read_text())
REPO = "theQuert/stima-api"
CFG = dict(reaper.DEFAULTS, IDLE_MINUTES="60", DONE_GRACE_MINUTES="5",
           CHECKBY_REPO=REPO, PROTECT="keep-*", NEVER_CLOSE="")
NOW = 1_800_000_000.0

# Recorded oracle briefs (delivery_state.py N --brief, stima-api 2026-11-03), trimmed to the lines the judge reads.
STOP_REPORTED = ("delivery #6842: reviewed (backend) -> stop no-production-authority  [55a3e777da574740]\n"
                 "  relay_ask_check judges #6845 NEEDS-RELAY (money): post one ask with the evidence\n"
                 "  stop: no-production-authority (reported)")
STOP_UNREPORTED = ("delivery #6374: pr-open (backend) -> stop same-root-cause-limit  [8602e7efeb294424]\n"
                   "  declared on the issue for this boundary and state\n"
                   "  stop: same-root-cause-limit; post once with <!-- stop:same-root-cause-limit -->")
WAIT_OWNER = ("delivery #6945: merged (backend) -> wait staging-window  [4aead3b97f60c276]\n"
              "  wake: refs/staging-verified/<S> containing 4394114e4567\n"
              "  owner: tech.stima.release-window-driver wakes it; no watcher needed, and the session may end")
WAIT_SCHEDULED = ("delivery #6633: pr-open (frontend) -> wait check-by  [421fc9d7f75665a6]\n"
                  "  then merge-gate: merge-gate completes on 3ac1ecc23859\n"
                  "  check-by scheduled for 2026-11-03T07:23:00Z; the stranded-step dispatcher wakes the session then: "
                  "end the turn.")
AGENT_MINE = ("delivery #7026: staging-verified (backend) -> agent check-by  [112250b17c86a9fd]\n"
              "  check-by 2026-11-03T05:15:00Z: PR #7033 merged.\n"
              "  claimant: claude session sid-1 (full-audits, lead); the step is that session's: hand it over while it "
              "lives (AGENTS.md, Deferred checks)")
AGENT_UNCLAIMED = "delivery #7050: unclaimed -> agent claim  [0000000000000000]\n  claim it first"
CLOSED = "delivery #6000: closed -> none  [aaaaaaaaaaaaaaaa]"
# A pane tail with a confirmation dialog (recorded shape of Claude Code's tool permission prompt).
DIALOG_PANE = " Bash command\n   rm -rf build\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n Esc to cancel"
# A wait whose check-by (ahead of NOW) the oracle says the dispatcher wakes: not the session's step.
WAIT_AHEAD = WAIT_SCHEDULED.replace("6633", "6634").replace("2026-11-03T07:23:00Z", "2027-02-01T08:00:00Z")
# The reviewer's false-claim branches (stima-api #7061 review, finding 1): none names an issue.
FALSE_CLAIM_BRANCHES = ("canary-main-1031", "chore/uiux-sync-1026", "uiux-accept-1029", "claude/prompt-size-403-4389")


REAL_REFRESH = reaper.refresh_briefs
_refresh_patch = mock.patch.object(reaper, "refresh_briefs", return_value=[])


class FreshState(unittest.TestCase):
    """Every test that touches the reaper's brief caches starts and ends with both empty, whatever ran before."""

    def setUp(self):
        reaper._brief_cache.clear()
        reaper._fresh_this_run.clear()
        self.addCleanup(reaper._brief_cache.clear)
        self.addCleanup(reaper._fresh_this_run.clear)


def setUpModule():
    # judge() confirms a DONE on briefs read fresh (stima-api#7904); these tests mock the oracle, so that read is off
    # unless a test turns the real one on (Confirmed)
    _refresh_patch.start()


def tearDownModule():
    _refresh_patch.stop()


def transcript(tmp, text="Merged.\n\nSESSION-DONE: nothing left, #7026 merged"):
    """transcript_facts() of a recorded transcript: a prompt 20 min ago, the reply 10 min ago."""
    path = tmp / "t.jsonl"
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))  # noqa: E731
    path.write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "timestamp": stamp(NOW - 1200), "message": {"content": "ship #7026"}},
        {"type": "assistant", "timestamp": stamp(NOW - 600), "message": {"content": [{"type": "text", "text": text}]}},
    ]) + "\n")
    return reaper.transcript_facts(path, NOW)


def session(**kw):
    s = {"kind": "interactive", "tmux": "work", "name": "work", "sid": "sid-1", "pid": 11, "status": "idle",
         "status_at": 1, "idle_min": 90.0, "bg_shells": [], "loop": False, "crons": 0, "scheduled": False,
         "sub_active": 0, "asking": False, "last_text": "", "text_at": 0, "prompt_at": 0, "screen_tail": "",
         "claims": [], "owned": [], "other_sids": [], "cwd": "/tmp/x", "never_kill": [], "descendants": 0, "fg": True,
         "vim": False}
    s.update(kw)
    return s


def wt(name, problems=(), branch="claude-7026-x", marker="sid-1"):
    return {"repo": Path("/r"), "path": Path("/w") / name, "gitdir": Path("/g") / name, "marker": marker,
            "branch": branch, "problems": list(problems)}


class Judge(unittest.TestCase):
    def judge(self, s, briefs=None, json_by_issue=None, named=(), **cfg):
        briefs = briefs or {}
        with mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, now: briefs.get(str(n))), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: list(w.get("problems", []))), \
             mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: (json_by_issue or {}).get(str(n))), \
             mock.patch.object(reaper, "oracle_claims", return_value=list(named)):
            return ss.judge(s, reaper, dict(CFG, **cfg), NOW)

    def test_working(self):
        self.assertEqual(self.judge(session(status="busy"))["state"], "WORKING")
        rec = self.judge(session(claims=[(REPO, "7026")], owned=[wt("a")]), {"7026": AGENT_MINE})
        self.assertEqual((rec["state"], rec["claims"][0]["mine"]), ("WORKING", True))
        self.assertIn("own-step:#7026 agent check-by", rec["reasons"])
        self.assertEqual(self.judge(session(idle_min=20))["reasons"], ["idle:20<60min"])
        self.assertEqual(self.judge(session(bg_shells=[5], sub_active=2))["reasons"], ["shell-child", "subagent-active"])

    def test_never_kill_and_child_processes_are_working(self):
        # finding 6: the dispatcher stops a DONE session, so a never-kill pid or a child process is never DONE
        rec = self.judge(session(kind="bg", name="tracker-x", tmux="tracker-x", never_kill=[4242], descendants=3))
        self.assertEqual((rec["state"], rec["bg_work"]), ("WORKING", ["never-kill:4242", "child-process:3"]))
        self.assertEqual(self.judge(session(descendants=1))["reasons"], ["child-process:1"])
        self.assertEqual(self.judge(session(never_kill=[70987]))["reasons"], ["never-kill:70987"])
        self.assertEqual(self.judge(session())["state"], "DONE")
        # a stop the session has not posted yet is still its step
        self.assertEqual(self.judge(session(claims=[(REPO, "6374")]), {"6374": STOP_UNREPORTED})["state"], "WORKING")

    def test_push_is_only_unpushed_work(self):
        rec = self.judge(session(claims=[(REPO, "6000")], owned=[wt("a", ["unpushed:a"])]), {"6000": CLOSED})
        self.assertEqual((rec["state"], rec["reasons"]), ("PUSH", ["unpushed:a"]))
        self.assertEqual(rec["worktrees"][0], {"path": "/w/a", "branch": "claude-7026-x", "dirty": False,
                                               "unpushed": True, "unchecked": False})

    def test_waiting_person_is_the_oracle_stop_or_a_dialog_never_a_keyword(self):
        rec = self.judge(session(claims=[(REPO, "6842")], owned=[wt("a", ["unpushed:a"])]), {"6842": STOP_REPORTED})
        self.assertEqual(rec["state"], "WAITING_PERSON")
        self.assertEqual(rec["claims"][0]["oracle_step"], "stop no-production-authority")
        self.assertEqual(self.judge(session(screen_tail=DIALOG_PANE))["reasons"], ["dialog"])
        self.assertEqual(self.judge(session(asking=True))["state"], "WAITING_PERSON")
        # "waits on Leo" in the text is not a state: with nothing else open the session is DONE
        self.assertEqual(self.judge(session(last_text="等 Leo 決定，需要授權"))["state"], "DONE")

    def test_unknown(self):
        self.assertEqual(self.judge(session(claims=[(REPO, "1")]))["reasons"], ["oracle-unknown:#1 unread"])
        self.assertEqual(self.judge(session(claims=[(REPO, "7050")]), {"7050": AGENT_UNCLAIMED})["state"], "UNKNOWN")
        other = REAL["real-shape-claimant-other-9004"]  # claimant `other-sid`, which is no live session here
        self.assertEqual(self.judge(session(claims=[(REPO, "9004")]), {"9004": other})["state"], "UNKNOWN")
        live = self.judge(session(claims=[(REPO, "9004")], other_sids=["other-sid"]), {"9004": other})
        self.assertEqual((live["state"], live["claims"][0]["mine"]), ("DONE", False))
        self.assertEqual(self.judge(session(owned=[wt("a", ["unchecked:a"])]))["state"], "UNKNOWN")
        with mock.patch.object(reaper, "worktree_state", side_effect=OSError("boom")):
            rec = ss.judge(session(owned=[wt("a")]), reaper, CFG, NOW)
        self.assertEqual((rec["state"], rec["reasons"]), ("UNKNOWN", ["error:OSError: boom"]))

    def test_done_is_mechanical(self):
        rec = self.judge(session(claims=[(REPO, "6945"), (REPO, "6633")], owned=[wt("a"), wt("b")]),
                         {"6945": WAIT_OWNER, "6633": WAIT_SCHEDULED})
        self.assertEqual(rec["state"], "DONE")
        self.assertEqual([c["mine"] for c in rec["claims"]], [False, False])
        self.assertEqual(self.judge(session())["reasons"], ["no claim", "idle 90>=60min"])
        self.assertEqual(self.judge(session(claims=[(REPO, "6311")]), {"6311": REAL["real-may-end-6311"]})["state"],
                         "DONE")
        # a wait that asks the session to record its check-by is still its step
        self.assertEqual(self.judge(session(claims=[(REPO, "6310")]), {"6310": REAL["real-wait-no-owner-6310"]})["state"],
                         "WORKING")
        # a named issue whose oracle claimant is this session counts as a claim
        rec = self.judge(session(), {"7026": AGENT_MINE}, named=[(REPO, "7026")])
        self.assertEqual((rec["state"], rec["claims"][0]["source"]), ("WORKING", "named"))

    def test_session_done_shortens_the_threshold_only_under_done_grace_apply(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        facts = transcript(tmp)
        # finding 2: the reaper's own idle_threshold(); DONE_GRACE=shadow (and off) keeps IDLE_MINUTES
        for grace in ("shadow", "off"):
            rec = self.judge(session(idle_min=10, **facts), DONE_GRACE=grace)
            self.assertEqual((rec["state"], rec["reasons"], rec["idle_threshold"]), ("WORKING", ["idle:10<60min"], 60.0))
        self.assertEqual(self.judge(session(idle_min=10, **facts), DONE_GRACE="apply")["state"], "DONE")
        self.assertEqual(self.judge(session(idle_min=3, **facts), DONE_GRACE="apply")["reasons"], ["idle:3<5min"])
        # the line does not override anything else
        rec = self.judge(session(idle_min=10, claims=[(REPO, "7026")], **facts), {"7026": AGENT_MINE}, DONE_GRACE="apply")
        self.assertEqual(rec["state"], "WORKING")
        self.assertEqual(self.judge(session(idle_min=10, last_text="SESSION-DONE: x"), DONE_GRACE="apply")["state"],
                         "WORKING")  # no text_at

    def test_background_loop_past_its_due_is_done(self):
        loop = session(kind="bg", name="loop #6837 check-by", tmux="loop #6837 check-by", sid="1be6c43d-bg")
        brief = {"6837": WAIT_OWNER.replace("6945", "6837")}
        past = self.judge(loop, brief, {"6837": {"pending_check_by": "2026-11-03T01:00:00Z"}})
        self.assertEqual((past["state"], past["claims"][0]["source"]), ("DONE", "name"))
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 1800))
        ahead = self.judge(loop, brief, {"6837": {"pending_check_by": soon}})
        self.assertEqual((ahead["state"], ahead["reasons"]), ("WORKING", ["check-by-ahead:#6837 " + soon]))
        self.assertEqual(self.judge(loop, brief, {})["state"], "UNKNOWN")  # the oracle could not say when it is due
        own = self.judge(loop, {"6837": AGENT_MINE.replace("sid-1", "1be6c43d-bg")}, {"6837": {"pending_check_by": ""}})
        self.assertEqual(own["state"], "WORKING")
        self.assertEqual(self.judge(dict(loop, name="merge-velocity wake 1103"))["state"], "DONE")

    def test_check_by_ahead_keeps_a_loop_only_within_its_idle_threshold(self):
        """stima-api#7061: a check-by many hours away holds a live slot and buys nothing (prompt cache TTL is 60 min)."""
        iso = lambda m: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + m * 60))  # noqa: E731
        loop = session(kind="bg", name="loop #6837 check-by", tmux="loop #6837 check-by", sid="1be6c43d-bg", idle_min=177.0)
        brief = {"6837": WAIT_OWNER.replace("6945", "6837")}
        far = self.judge(loop, brief, {"6837": {"pending_check_by": iso(21 * 60)}})
        self.assertEqual(far["state"], "DONE")
        near = self.judge(loop, brief, {"6837": {"pending_check_by": iso(30)}})
        self.assertEqual((near["state"], near["reasons"]), ("WORKING", ["check-by-ahead:#6837 " + iso(30)]))
        fresh = self.judge(dict(loop, idle_min=20.0), brief, {"6837": {"pending_check_by": iso(21 * 60)}})
        self.assertEqual((fresh["state"], fresh["reasons"][0][:5]), ("WORKING", "idle:"))

    def test_loop_whose_step_belongs_to_another_session_is_done(self):
        """stima-api#7061 follow-up: `loop #6953` idle 274 min held a slot because the claimant (pr-drain) is not it."""
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 12 * 3600))
        loop = session(kind="bg", name="loop #6953 check-by", tmux="loop #6953 check-by", sid="1be6c43d-bg", idle_min=274.0)
        claim = ("delivery #6953: reviewed (backend) -> agent claim  [0000000000000001]\n"
                 "  claimant: claude session d51d6e58-1082-4130-8943-4a6dc14d588f (pr-drain); the step is that "
                 "session's: hand it over while it lives")
        js = {"6953": {"pending_check_by": iso}}
        rec = self.judge(loop, {"6953": claim}, js)
        self.assertEqual(rec["state"], "DONE")
        self.assertEqual((rec["claims"][0]["mine"], rec["claims"][0]["oracle_step"]), (False, "agent claim"))
        self.assertIn("#6953 agent claim (not its step)", rec["reasons"])
        # claimant is this loop (8-hex prefix or full id): still its step
        mine = claim.replace("d51d6e58-1082-4130-8943-4a6dc14d588f", "1be6c43d-bg")
        self.assertEqual(self.judge(loop, {"6953": mine}, js)["state"], "WORKING")
        # no claimant line: unchanged (unclaimed stays UNKNOWN)
        self.assertEqual(self.judge(loop, {"6953": AGENT_UNCLAIMED}, js)["state"], "UNKNOWN")
        # #6198 shape: a due `agent check-by` served by the loop stays UNKNOWN as before, claimant elsewhere or not
        cb = AGENT_MINE.replace("sid-1 (full-audits, lead)", "fd576cac-1111-2222-3333-444455556666 (ci)")
        self.assertEqual(self.judge(loop, {"6953": cb}, js)["state"], "UNKNOWN")
        # an interactive named claim with a dead claimant is unchanged too
        self.assertEqual(self.judge(session(claims=[(REPO, "6953")]), {"6953": claim})["state"], "UNKNOWN")

    def test_an_interactive_branch_claim_is_unchanged_by_a_far_check_by(self):
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 21 * 3600))
        s = session(claims=[(REPO, "6837")])
        rec = self.judge(s, {"6837": WAIT_OWNER.replace("6945", "6837")}, {"6837": {"pending_check_by": iso}})
        self.assertEqual((rec["state"], rec["claims"][0]["source"]), ("DONE", "branch"))

    def test_branch_claims_follow_a_slash_never_a_hyphen(self):
        # finding 1: the regex of f9fdaec; a hyphen never starts the number
        for branch, n in (("claude/7023-no-signature", "7023"), ("fix/6945-p3-followups", "6945"),
                          ("claude/6843-helmway-acl", "6843"), ("7061-session-state", "7061")):
            self.assertEqual(reaper.ISSUE_RE.search(branch).group(1), n, branch)
        for branch in (*FALSE_CLAIM_BRANCHES, "claude-7023-no-signature", "ci-6338-relay-same-change-rebind",
                       "t120-org-alert", "claude-compact-busy-queue", "feat/t24-x", "claude-acceptance-bc-20261103"):
            self.assertIsNone(reaper.ISSUE_RE.search(branch), branch)

    def gather(self, branches):
        """gather() over one interactive session that owns a worktree per branch, and one unattached bg loop."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "sessions").mkdir()
        (tmp / "sessions" / "11.json").write_text(json.dumps(
            {"kind": "interactive", "pid": 11, "procStart": "A", "sessionId": "sid-1", "tmux": "work:0.%7",
             "status": "idle", "statusUpdatedAt": (NOW - 5400) * 1000, "cwd": "/w/a", "name": "full-audits"}))
        (tmp / "sessions" / "12.json").write_text(json.dumps(
            {"kind": "bg", "pid": 12, "procStart": "B", "sessionId": "1be6c43d-bg", "status": "idle",
             "statusUpdatedAt": (NOW - 19000) * 1000, "cwd": "/tmp", "name": "loop #6837 check-by"}))
        state = dict(session="full-audits", session_id="$1", pane_pid=10, cx=2, cy=0, alone=True, screen="❯ ")
        wts = [dict(wt(f"w{i}", branch=b), path=Path("/w/a") if i == 0 else Path(f"/w/x{i}"))
               for i, b in enumerate(branches)]
        returns = {"ps_table": {10: (1, "P", "-zsh"), 11: (10, "A", "claude"), 12: (1, "B", "claude --bg")},
                   "worktrees": wts, "gh_repo": REPO, "pane_state": state, "foreground": True, "vim_mode": False,
                   "subagent_activity": 0, "transcript_path": None, "attached_pane": None}
        with mock.patch.multiple(reaper, SESSIONS_DIR=tmp / "sessions"), \
             mock.patch.multiple(reaper, **{k: mock.Mock(return_value=v) for k, v in returns.items()}):
            return reaper.gather(CFG, NOW), reaper.gather(CFG, NOW, include_bg=True)

    def test_false_claim_branches_claim_nothing_in_gather(self):
        plain, _ = self.gather(list(FALSE_CLAIM_BRANCHES))
        self.assertEqual([s["claims"] for s in plain], [[]])
        self.assertTrue(plain[0]["claim_why"].startswith("no-issue-branch:"), plain[0]["claim_why"])
        plain, both = self.gather(["claude/7023-no-signature"])
        self.assertEqual([s["claims"] for s in plain], [[(REPO, "7023")]])
        self.assertEqual([s["sid"] for s in both], ["sid-1", "1be6c43d-bg"])
        bg = both[1]
        self.assertEqual((bg["unattached"], bg["pane"], bg["tmux"], bg["fg"]), (True, "", "loop #6837 check-by", False))
        self.assertEqual([why for _, why, _ in reaper.SKIPPED], ["kind:bg"])  # still an unjudged row in the report

    def test_a_bg_loop_is_not_another_live_session_for_an_attached_one(self):
        # finding 8: other_sids from attached sessions only, as before include_bg
        plain, both = self.gather(["claude/6837-x"])
        self.assertEqual((plain[0]["other_sids"], both[0]["other_sids"]), ([], []))
        self.assertEqual(both[0]["other_claims"], set())
        self.assertEqual(both[1]["other_sids"], ["sid-1"])  # the unattached one still sees the attached ones
        # the loop holds #6837: its claimant line must not make the interactive session's claim `ended` (closed)
        brief = AGENT_MINE.replace("7026", "6837").replace("sid-1", "1be6c43d-bg")
        s = dict(both[0], last_text="next I will run the tests", asking=False, loop=False, crons=0, scheduled=False,
                 bg_shells=[], idle_min=90.0)
        with mock.patch.object(reaper, "oracle_brief", return_value=brief), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            self.assertEqual(reaper._decide(dict(s), CFG, NOW), ["issue-unknown:#6837"])


class JudgeTimeout(unittest.TestCase):
    def test_hung_judgement_is_kept_and_others_judged(self):
        sessions = [session(sid="hang", name="hang"), session(sid="ok1", name="ok1"), session(sid="ok2", name="ok2")]
        real = ss.judge

        def fake(s, r, cfg, now):
            if s["sid"] == "hang":
                time.sleep(30)
            return real(s, r, cfg, now)
        with mock.patch.object(ss, "judge", side_effect=fake), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_claims", return_value=[]):
            t0 = time.monotonic()
            recs = ss.judge_all(reaper, sessions, dict(CFG, JUDGE_TIMEOUT_SECONDS="0.3"), NOW, workers=1)
            took = time.monotonic() - t0
        self.assertLess(took, 5)
        self.assertEqual((recs[0]["state"], recs[0]["reasons"]), ("UNKNOWN", ["judge-timeout"]))
        self.assertEqual([r["state"] for r in recs[1:]], ["DONE", "DONE"])


class OracleReads(unittest.TestCase):
    """stima-api#7904: only a session a run can close pays for the oracle."""

    def run_judge(self, s, briefs=None, **cfg):
        calls = []

        def brief(r, n, c, now):
            calls.append(("brief", str(n)))
            return (briefs or {}).get(str(n))

        def js(r, n, c):
            calls.append(("json", str(n)))
        with mock.patch.object(reaper, "oracle_brief", side_effect=brief), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: list(w.get("problems", []))), \
             mock.patch.object(reaper, "oracle_json", side_effect=js), \
             mock.patch.object(reaper, "oracle_claims", side_effect=lambda *a: calls.append(("named",)) or []):
            return ss.judge(s, reaper, dict(CFG, **cfg), NOW), calls

    def test_a_busy_session_with_claims_makes_no_oracle_call_and_is_working(self):
        for status in ("busy", "shell", "waiting"):
            rec, calls = self.run_judge(session(status=status, idle_min=500, claims=[(REPO, "7026"), (REPO, "6945")]),
                                        {"7026": AGENT_MINE})
            self.assertEqual((calls, rec["state"], rec["reasons"]), ([], "WORKING", [f"status:{status}"]))
            self.assertEqual([(c["issue"], c["read"]) for c in rec["claims"]], [(7026, False), (6945, False)])

    def test_a_session_idle_under_the_threshold_makes_no_oracle_call(self):
        rec, calls = self.run_judge(session(idle_min=59, claims=[(REPO, "7026")], owned=[wt("a")]), {"7026": AGENT_MINE})
        self.assertEqual((calls, rec["state"], rec["reasons"]), ([], "WORKING", ["idle:59<60min"]))
        rec, calls = self.run_judge(session(kind="bg", name="loop #7026 x", idle_min=10))
        self.assertEqual((calls, rec["state"]), ([], "WORKING"))
        self.assertEqual(rec["claims"][0]["source"], "name")  # the loop's #N is listed, unread

    def test_the_done_grace_threshold_decides_when_the_oracle_is_read(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        facts = transcript(tmp)  # a session that said SESSION-DONE
        for grace in ("shadow", "off"):  # the grace is not live: IDLE_MINUTES holds
            rec, calls = self.run_judge(session(idle_min=10, claims=[(REPO, "6000")], **facts), {"6000": CLOSED},
                                        DONE_GRACE=grace)
            self.assertEqual(calls, [])
        rec, calls = self.run_judge(session(idle_min=10, claims=[(REPO, "6000")], **facts), {"6000": CLOSED},
                                    DONE_GRACE="apply")
        self.assertEqual((calls, rec["state"]), ([("brief", "6000")], "DONE"))  # past the 5 minute grace

    def test_a_session_idle_long_enough_is_read_and_judged_as_before(self):
        rec, calls = self.run_judge(session(claims=[(REPO, "7026")]), {"7026": AGENT_MINE})
        self.assertEqual((calls, rec["state"], rec["claims"][0]["mine"]), ([("brief", "7026")], "WORKING", True))
        self.assertNotIn("read", rec["claims"][0])
        rec, calls = self.run_judge(session(claims=[(REPO, "6000")]), {"6000": CLOSED})
        self.assertEqual((calls, rec["state"]), ([("brief", "6000")], "DONE"))
        rec, calls = self.run_judge(session(), named=None)  # no branch claim: the named-issue lookup is asked
        self.assertEqual(calls, [("named",)])

    def test_judge_all_judges_the_candidates_first_longest_idle_first_and_returns_input_order(self):
        order = []
        sessions = [session(sid="b", name="b", status="busy", idle_min=900, claims=[(REPO, "1")]),
                    session(sid="y", name="y", idle_min=30, claims=[(REPO, "2")]),
                    session(sid="m", name="m", idle_min=100, claims=[(REPO, "3")]),
                    session(sid="o", name="o", idle_min=300, claims=[(REPO, "4")])]
        with mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, now: order.append(str(n))), \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_json", return_value=None), \
             mock.patch.object(reaper, "oracle_claims", return_value=[]):
            recs = ss.judge_all(reaper, sessions, CFG, NOW, workers=1)
        self.assertEqual(order, ["4", "3"])  # only the two candidates, 300 minutes idle before 100
        self.assertEqual([x["sid"] for x in recs], ["b", "y", "m", "o"])


class Confirmed(FreshState):
    """stima-api#7904: DONE is what the dispatcher stops a session on, and the brief cache outlives a run: a DONE stands
    only on briefs read in this run."""

    def setUp(self):
        super().setUp()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.cfg = dict(CFG, ORACLE_CACHE_DIR=d, ORACLE_ROOT=d)
        p = mock.patch.object(reaper, "refresh_briefs", REAL_REFRESH)
        p.start()
        self.addCleanup(p.stop)

    def judge(self, s, cached, fresh, js=None):
        """judge() of `s` when run A cached `cached` for #6945 and the oracle answers `fresh` now; (record, reads)."""
        with mock.patch.object(reaper, "run", return_value=(0, cached)):
            reaper.oracle_brief(REPO, "6945", self.cfg, NOW)  # an earlier run, inside the 45 minute TTL
        reaper._brief_cache.clear()
        reaper._fresh_this_run.clear()  # a new process: nothing read yet
        with mock.patch.object(reaper, "run", return_value=(0, fresh)) as run, \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_json", return_value=js):
            rec = ss.judge(s, reaper, self.cfg, NOW)
            return rec, run.call_count

    def test_a_cached_wait_that_is_now_an_agent_step_is_not_done(self):
        rec, reads = self.judge(session(claims=[(REPO, "6945")]), WAIT_OWNER, AGENT_UNCLAIMED.replace("7050", "6945"))
        self.assertEqual((rec["state"], reads), ("UNKNOWN", 1))
        self.assertIn("fresh-brief-changed:#6945", rec["reasons"])

    def test_a_done_that_survives_the_fresh_read_costs_one_read_and_confirm_close_adds_none(self):
        s = session(claims=[(REPO, "6945")])
        rec, reads = self.judge(s, WAIT_OWNER, WAIT_OWNER)
        self.assertEqual((rec["state"], reads), ("DONE", 1))
        with mock.patch.object(reaper, "run", side_effect=AssertionError("a second read")):
            self.assertEqual(reaper.refresh_briefs(s, self.cfg, NOW), [])  # what confirm_close() asks
        self.assertEqual(reaper._brief_cache[(REPO, "6945")], WAIT_OWNER)

    def test_a_loop_whose_cached_check_by_wait_has_expired_is_not_done(self):
        loop = session(kind="bg", name="loop #6945 check-by", tmux="loop #6945 check-by")
        due = {"pending_check_by": ""}  # a fresh oracle_json that sees no pending check-by
        rec, reads = self.judge(loop, WAIT_OWNER, WAIT_OWNER, due)
        self.assertEqual((rec["state"], reads), ("DONE", 1))  # the cached wait, still a wait: unchanged
        rec, reads = self.judge(loop, WAIT_OWNER, AGENT_MINE.replace("7026", "6945"), due)
        self.assertEqual((rec["state"], reads), ("WORKING", 1))  # the wait is now this session's agent step

    def interleaved(self, fresh_read):
        """Session X (`loop #6945`) is judged on the cached brief S; during its `oracle_json` wait another session's
        judgement reads the same key fresh (`fresh_read`: what the oracle answers); then X's DONE is confirmed."""
        loop = session(kind="bg", name="loop #6945 check-by", tmux="loop #6945 check-by")
        with mock.patch.object(reaper, "run", return_value=(0, WAIT_OWNER)):
            reaper.oracle_brief(REPO, "6945", self.cfg, NOW)  # run A's brief: S
        reaper._brief_cache.clear()
        reaper._fresh_this_run.clear()
        seen = []

        def other_session_reads(repo, n, cfg):
            if not seen:  # thread B: fresh-reads the key X already used, and stores it
                seen.append(reaper.fresh_brief(REPO, "6945", self.cfg, NOW))
            return {"pending_check_by": ""}
        with mock.patch.object(reaper, "run", return_value=fresh_read) as run, \
             mock.patch.object(reaper, "worktree_state", return_value=[]), \
             mock.patch.object(reaper, "oracle_json", side_effect=other_session_reads):
            rec = ss.judge(loop, reaper, self.cfg, NOW)
        return rec, run.call_count, seen

    def test_a_done_on_a_brief_another_session_replaced_in_this_run_is_judged_again_on_the_new_one(self):
        rec, reads, seen = self.interleaved((0, AGENT_MINE.replace("7026", "6945")))
        self.assertEqual(seen, [AGENT_MINE.replace("7026", "6945")])
        self.assertEqual((rec["state"], reads), ("WORKING", 1))  # not DONE on S; judged on the new value, one read
        self.assertIn("own-step:#6945 agent check-by", rec["reasons"])
        self.assertIn("fresh-brief-changed:#6945", rec["reasons"])

    def test_a_done_whose_key_another_session_failed_to_read_is_not_done(self):
        rec, reads, seen = self.interleaved((1, ""))
        self.assertEqual(seen, [None])
        self.assertNotEqual(rec["state"], "DONE")
        self.assertEqual((rec["state"], reads), ("UNKNOWN", 1))

    def test_a_done_on_a_brief_that_stayed_the_same_is_confirmed_without_a_second_read(self):
        rec, reads, seen = self.interleaved((0, WAIT_OWNER))
        self.assertEqual((rec["state"], reads), ("DONE", 1))
        self.assertNotIn("fresh-brief-changed:#6945", rec["reasons"])

    def test_a_not_done_session_is_not_read_again(self):
        rec, reads = self.judge(session(claims=[(REPO, "6945")], status="busy"), WAIT_OWNER, WAIT_OWNER)
        self.assertEqual((rec["state"], reads), ("WORKING", 0))

    def test_a_failed_confirmation_is_not_done(self):
        with mock.patch.object(reaper, "refresh_briefs", side_effect=OSError("boom")), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            rec = ss.judge(session(), reaper, self.cfg, NOW)
        self.assertEqual((rec["state"], rec["reasons"]), ("UNKNOWN", ["error:OSError: boom"]))


class ClaimStepTrailer(unittest.TestCase):
    """claim_step reads the deciding line before the oracle's trailer (stima-api#7061: `loop #3041 check-by` stayed UNKNOWN)."""
    HEAD = ("delivery #9: serving-verified (none) -> wait check-by  [abc]\n  then acceptance: ...\n"
            "  wake: 2026-11-09T01:00:00Z: ...\n")
    OWNER = "  owner: tech.stima.stranded-step-dispatcher wakes it; no watcher needed, and the session may end"
    JUDGE = "\n  judge: none (the session is woken)"
    BOARD = "\nboard: \u672c\u5730\u63a8\u7b97 \u9032\u5ea6 5% (\u968e\u6bb5) \u968e\u6bb5 wait check-by \u958b\u59cb\u5be6\u4f5c \u7121 \u8017\u6642 \u7121"
    RECORD = "  record `check-by 2026-11-09T01:00:00Z` on the issue: the wake is scheduled by that comment"

    def step(self, brief):
        return ss.claim_step(reaper, brief, "sid-x")

    def test_owner_line_then_judge_and_board_ends_the_wait(self):
        self.assertEqual(self.step(self.HEAD + self.OWNER + self.JUDGE + self.BOARD)[1], False)

    def test_owner_line_then_board_only_ends_the_wait(self):
        self.assertEqual(self.step(self.HEAD + self.OWNER + self.BOARD)[1], False)

    def test_owner_line_alone_still_ends_the_wait(self):
        self.assertEqual(self.step(self.HEAD + self.OWNER)[1], False)

    def test_record_check_by_with_a_trailer_is_mine(self):
        self.assertEqual(self.step(self.HEAD + self.RECORD + self.JUDGE + self.BOARD)[1], True)

    def test_free_text_owner_line_mid_brief_ends_nothing(self):
        self.assertIsNone(self.step(self.HEAD + self.OWNER + "\n  some other line" + self.BOARD)[1])


class File(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_write_read_and_staleness(self):
        rec = {"sid": "abcdef12-3456", "state": "DONE", "name": "x"}
        path = ss.write(ss.document([rec], NOW), self.tmp / "s" / "sessions.json")
        doc = ss.read(path, NOW + 60)
        self.assertEqual((doc["counts"]["DONE"], doc["sessions"]), (1, [rec]))
        self.assertIsNone(ss.read(path, NOW + ss.MAX_AGE_SECONDS + 1))
        self.assertIsNone(ss.read(self.tmp / "missing.json", NOW))
        self.assertEqual(ss.lookup(doc, "abcdef12")["state"], "DONE")
        self.assertIsNone(ss.lookup(doc, "abcdef1"))  # under 8 characters
        path.write_text(json.dumps(dict(doc, version=99)))
        self.assertIsNone(ss.read(path, NOW))
        with mock.patch.dict(os.environ, {ss.ENV_FILE: str(self.tmp / "env.json")}):
            self.assertEqual(ss.default_path(self.tmp / "ignored"), self.tmp / "env.json")


    def test_only_the_live_config_writes_the_live_file(self):
        # finding 5: state_file() and the session_state.py CLI
        live_file, live_conf = self.tmp / "live.json", self.tmp / "session-reaper.conf"
        live_conf.write_text("APPLY=1\n")
        copy, own = self.tmp / "copy.conf", self.tmp / "own"
        copy.write_text(f"STATE_DIR={own}\n")
        bare, same = self.tmp / "bare.conf", self.tmp / "same.conf"
        bare.write_text("APPLY=0\n")
        same.write_text(f"STATE_DIR={self.tmp / 'home' / '.cc-reaper' / 'state'}\n")
        with mock.patch.dict(os.environ, {ss.ENV_FILE: str(live_file)}), \
             mock.patch.object(reaper, "CONFIG", live_conf), mock.patch.object(reaper, "HOME", self.tmp / "home"):
            self.assertEqual(reaper.state_file(reaper.load_config(live_conf), True, ss), live_file)
            self.assertEqual(reaper.state_file(reaper.load_config(copy), False, ss), own / "sessions.json")
            self.assertIsNone(reaper.state_file(reaper.load_config(bare), False, ss))
            self.assertIsNone(reaper.state_file(reaper.load_config(same), False, ss))  # its STATE_DIR is the live one
            self.assertTrue(reaper.live_config(str(live_conf)) and not reaper.live_config(str(copy)))
            s = session()
            with mock.patch.object(ss, "load_reaper", return_value=reaper), \
                 mock.patch.object(reaper, "gather", return_value=[s]), mock.patch.object(reaper, "prefetch"), \
                 mock.patch.object(reaper, "oracle_brief", return_value=None), \
                 mock.patch.object(reaper, "oracle_claims", return_value=[]), \
                 mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(ss.main(["--config", str(bare)]), 2)
                self.assertEqual(ss.main(["--config", str(copy)]), 0)
                self.assertFalse(live_file.exists())
                # review 2, P3: --out may not point a non-live run at the live file either
                self.assertEqual(ss.main(["--config", str(copy), "--out", str(live_file)]), 2)
                self.assertFalse(live_file.exists())
                self.assertEqual(ss.read(own / "sessions.json", time.time())["counts"]["DONE"], 1)
                self.assertEqual(ss.main(["--config", str(live_conf)]), 0)
                self.assertEqual(ss.read(live_file, time.time())["counts"]["DONE"], 1)


class ReaperConsumes(unittest.TestCase):
    """decide() reads the state through its own STATE_DONE column, and every existing gate still holds."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def state(self, st="DONE", claims=()):
        return {"state": st, "claims": [{"issue": int(n), "repo": REPO, "oracle_step": "wait check-by"}
                                        for n in claims], "reasons": []}

    def done(self, **kw):
        """A session the state calls DONE whose one claim the oracle says is a check-by wait another party wakes
        (see dec()): the oracle's soft `issue-unknown:#6634` is all that keeps it."""
        kw.setdefault("claims", [(REPO, "6634")])
        kw.setdefault("state", self.state(claims=["6634"]))
        kw.setdefault("last_text", "all good")
        return session(prompt_at=NOW - 9000, **kw)

    def dec(self, s, **cfg):
        return self.decide(s, {"6634": WAIT_AHEAD}, bound=True, **cfg)

    def decide(self, s, briefs=None, checkby="UNKNOWN", bound=False, base=None, **cfg):
        # the STATE_DONE column alone: the not-mine close (apply by default, stima-api#12453) would end the claim first
        cfg = dict(dict(CFG, ORACLE_NOT_MINE="shadow") if base is None else base, **cfg)
        with mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, now: (briefs or {}).get(str(n))), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: list(w.get("problems", []))), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "checkby_state", return_value=checkby), \
             mock.patch.object(reaper, "oracle_claims", return_value=[]), \
             mock.patch.object(reaper, "wait_bound", return_value=bound), \
             mock.patch.object(reaper, "transcript_path",
                               side_effect=lambda sid: None if s.get("_no_transcript") else Path("/x/t.jsonl")):
            return reaper.decide(s, cfg, NOW)

    def test_the_state_has_its_own_column(self):
        s = self.done()
        self.assertEqual(self.dec(s, STATE_DONE="shadow"), ["issue-unknown:#6634"])
        self.assertEqual(s["state_shadow"], "STATE_DONE")
        self.assertIn("would-close: state DONE (STATE_DONE shadow)", reaper.report_line(dict(s, descendants=0), [], "x"))
        # ORACLE_NOT_MINE=apply does not close on the state: only STATE_DONE does
        s = self.done(last_text="要不要繼續？請確認")  # a waiting keyword keeps it
        self.assertTrue(any(k.startswith("waiting") for k in self.dec(s, ORACLE_NOT_MINE="apply")))
        self.assertNotIn("state_close", s)
        s = self.done()
        self.assertEqual(self.dec(s, STATE_DONE="apply"), [])
        self.assertEqual(s["state_close"], "STATE_DONE")
        s = self.done()
        self.assertEqual(self.dec(s, STATE_DONE="off"), ["issue-unknown:#6634"])
        self.assertNotIn("state_shadow", s)

    def test_with_no_conf_line_the_not_mine_and_the_state_done_paths_close(self):
        # stima-api#12453: both were shadow by default and no round ever counted (no candidate), so neither ever closed
        cfg = dict(reaper.load_config(self.tmp / "absent.conf"), PROTECT="keep-*", NEVER_CLOSE="uiux*", DISPATCH_FILE="")
        s = self.done(state=None)  # ORACLE_NOT_MINE: the claim is a wait on this session's own check-by, still ahead
        self.assertEqual(self.dec(s, base=cfg), [])
        self.assertEqual((list(s["oracle_not_mine"]), "oracle_not_mine_shadow" in s), (["6634"], False))
        # STATE_DONE: the state calls it DONE and an open pull request (a STATE_SOFT keep) is all that is left
        s = self.done(owned=[wt("a", ["open-pr:theQuert/stima-api#1"])])
        self.assertEqual(self.dec(s, base=cfg), [])
        self.assertEqual((s.get("state_close"), "state_shadow" in s), ("STATE_DONE", False))
        for kw, reason in ((dict(tmux="keep-me"), "protected"), (dict(tmux="uiux-work"), "never-close:uiux-work")):
            for shape in (dict(state=None), dict(owned=[wt("a", ["open-pr:theQuert/stima-api#1"])])):
                with self.subTest(reason=reason, shape=list(shape)):
                    s = self.done(**kw, **shape)
                    self.assertIn(reason, self.dec(s, base=cfg))
                    self.assertNotIn("state_close", s)

    def test_a_reply_that_asks_the_person_is_not_closed_as_not_mine(self):
        # stima-api#12453 C.2: a plain English question carries no WAITING_RE keyword; the not-mine close must not end
        # a session waiting on the person in its own conversation. A plain statement is still closed (control).
        for text, keep in (("Leaning to option B over A.\nShould I go with B?", ["issue-unknown:#6634"]),
                           ("Option B is in place; the check-by wakes me.", [])):
            with self.subTest(text=text):
                s = self.done(state=None, last_text=text)
                self.assertEqual(self.dec(s, base=CFG), keep)
                self.assertEqual(bool(s.get("oracle_not_mine")), not keep)

    def test_a_session_with_no_readable_reply_is_not_closed_as_not_mine(self):
        # stima-api#12453 N2: with no reply to read (empty last_text, or no transcript, DONE_RELEASE's `no-transcript`)
        # neither the BLOCKED:#N nor the question gate can see it, so the claim stays unknown
        for text, gone, keep in (("", False, ["issue-unknown:#6634"]), ("  \n", False, ["issue-unknown:#6634"]),
                                 ("Option B is in place; the check-by wakes me.", True, ["issue-unknown:#6634"]),
                                 ("Option B is in place; the check-by wakes me.", False, [])):
            with self.subTest(text=text, gone=gone):
                s = self.done(state=None, last_text=text, _no_transcript=gone)
                self.assertEqual(self.dec(s, base=CFG), keep)
                self.assertEqual(bool(s.get("oracle_not_mine")), not keep)

    def test_a_not_mine_close_is_counted_as_acted(self):
        # the Close paths row printed `acted 0` for ORACLE_NOT_MINE whatever it closed (stima-api#12453: apply by default)
        s, state = self.done(state=None), self.done(owned=[wt("a", ["open-pr:theQuert/stima-api#1"])])
        both = dict(ORACLE_NOT_MINE="apply", STATE_DONE="apply")
        self.assertEqual((self.dec(s, **both), self.dec(state, **both)), ([], []))
        seen = [(s, [], "reaped, verified"), (state, [], "reaped, verified")]
        rows = reaper.path_rows(dict(CFG, ORACLE_NOT_MINE="apply", STATE_DONE="apply"), True, seen, [], 0, [], 0)
        self.assertEqual((rows["ORACLE_NOT_MINE"], rows["STATE_DONE"]), (("apply", 0, 1), ("apply", 0, 1)))

    def test_a_claim_less_done_session_is_never_released_by_the_state(self):
        """stima-api #7079: the inbox DONE header was the only release for a claim-less session besides its own
        SESSION-DONE line, which decide() reads before the state; with the header gone the state holds it."""
        for mode in ("shadow", "apply"):
            with self.subTest(mode):
                s = self.done(claims=[], state=self.state())
                self.assertEqual(self.decide(s, STATE_DONE=mode), ["claim-unknown"])
                self.assertEqual(s["state_held"], "no-claim")
                self.assertNotIn("state_shadow", s)
                self.assertNotIn("state_close", s)
        self.assertFalse(hasattr(reaper, "noclaim_done"))

    def test_a_claimed_done_session_closes_only_when_claim_class_ends_every_claim(self):
        claimed = dict(session(claims=[(REPO, "6634")], last_text="all good"), state=self.state(claims=["6634"]))
        self.assertEqual(self.decide(dict(claimed, state=None), {"6634": WAIT_AHEAD}), ["issue-unknown:#6634"])
        s = dict(claimed, last_text="")  # stima-api#12453 N2: no reply to read, the state does not release it either
        self.assertEqual(self.decide(s, {"6634": WAIT_AHEAD}, bound=True, STATE_DONE="apply"), ["issue-unknown:#6634"])
        self.assertEqual((s["state_held"], s.get("oracle_not_mine")), ("claim #6634: unknown", None))
        s = dict(claimed)  # the wait's check-by is not bound to this session: claim_class() keeps it
        self.assertEqual(self.decide(s, {"6634": WAIT_AHEAD}, STATE_DONE="apply"), ["issue-unknown:#6634"])
        self.assertEqual(s["state_held"], "claim #6634: unknown")
        s = dict(claimed)
        self.assertEqual(self.decide(s, {"6634": WAIT_AHEAD}, bound=True, STATE_DONE="apply"), [])
        self.assertEqual(s["oracle_not_mine"], {"6634": "state DONE: wait check-by"})  # kept, not released
        s = dict(claimed)  # an unread brief: unknown, kept
        self.assertEqual(self.decide(s, {}, bound=True, STATE_DONE="apply"), ["issue-unknown:#6634"])

    def test_a_question_to_a_person_keeps_a_done_session(self):
        # finding 3: `waiting` and `owed-step:` are not soft for the state
        self.assertFalse(any(k.startswith(reaper.STATE_SOFT) for k in ("waiting", "waiting-keyword", "owed-step:#1")))
        for text in ("要不要我改成 B 方案？等你回覆", "Should I go with option B? 請確認"):
            with self.subTest(text):
                s = self.done(last_text=text)
                keep = self.dec(s, STATE_DONE="apply")
                self.assertTrue(any(k.startswith("waiting") for k in keep), keep)
                self.assertNotIn("state_close", s)
        # the same session judged end to end: the state calls it DONE (it never reads keywords), the reaper keeps it
        s = self.done(last_text="要不要我改成 B 方案？等你回覆", state=None)
        with mock.patch.object(reaper, "oracle_brief", return_value=WAIT_AHEAD), \
             mock.patch.object(reaper, "wait_bound", return_value=True), \
             mock.patch.object(reaper, "oracle_claims", return_value=[]):
            s["state"] = ss.judge(dict(s), reaper, CFG, NOW)
        self.assertEqual(s["state"]["state"], "DONE")
        self.assertTrue(any(k.startswith("waiting") for k in self.dec(s, STATE_DONE="apply")))

    def test_existing_gates_hold_under_state_done_apply(self):
        # stima-api#12453 Q3: a NEVER_CLOSE name is a keep of decide() itself, so the state never reaches its gate.
        # Under the defaults (ORACLE_NOT_MINE=apply) a BLOCKED:#N reply keeps its claim unknown, so the state's claim
        # gate holds it before its own blocked gate is reached.
        cases = {None: (dict(tmux="uiux-work"), ["never-close:uiux-work", "issue-unknown:#6634"]),
                 "claim #6634: unknown": (dict(last_text="all good, BLOCKED:#7100 on Leo"), ["issue-unknown:#6634"])}
        for held, (kw, keep) in cases.items():
            with self.subTest(held):
                s = self.done(**kw)
                self.assertEqual(self.dec(s, base=CFG, STATE_DONE="apply", NEVER_CLOSE="uiux*"), keep)
                self.assertEqual((s.get("state_held"), "state_close" in s), (held, False))
                self.assertFalse(s.get("oracle_not_mine"))
        # a claim ended without the not-mine rule (its issue is closed) still reaches the state's own BLOCKED:#N gate
        s = self.done(last_text="all good, BLOCKED:#7100 on Leo", owned=[wt("a", ["open-pr:theQuert/stima-api#1"])])
        self.assertEqual(self.decide(s, {"6634": CLOSED}, base=CFG, STATE_DONE="apply"),
                         ["open-pr:theQuert/stima-api#1"])
        self.assertEqual((s.get("state_held"), "state_close" in s), ("blocked:#7100", False))
        # a claimed stop with a wake line closes only once its check-by is CLEAR
        stop = STOP_REPORTED + "\n  wake: a person answers on the issue"
        claimed = dict(session(claims=[(REPO, "6842")], last_text="all good"), state=self.state(claims=["6842"]))
        s = dict(claimed)
        self.assertEqual(self.decide(s, {"6842": stop}, checkby="OPEN", STATE_DONE="apply"), ["issue-unknown:#6842"])
        self.assertEqual(s["state_held"], "claim #6842: unknown")
        s = dict(claimed)
        self.assertEqual(self.decide(s, {"6842": stop}, checkby="CLEAR", STATE_DONE="apply"), [])
        s = dict(claimed, tmux="homepage-x")  # NEVER_CLOSE wins over a claim claim_class() would end
        self.assertEqual(self.decide(s, {"6842": stop}, checkby="CLEAR", STATE_DONE="apply", NEVER_CLOSE="homepage*"),
                         ["never-close:homepage-x", "issue-unknown:#6842"])
        self.assertNotIn("state_close", s)
        self.assertEqual(reaper.state_gates(s, dict(CFG, NEVER_CLOSE="homepage*"), [], NOW), "never-close")

    def test_the_guards_still_keep(self):
        cases = {"unpushed:a": dict(owned=[wt("a", ["unpushed:a"])]), "protected": dict(tmux="keep-me"),
                 "subagent-active": dict(sub_active=1), "vim-mode": dict(vim=True), "never-kill:7": dict(never_kill=[7]),
                 "kind:bg": dict(kind="bg"), "status:busy": dict(status="busy")}
        for reason, kw in cases.items():
            with self.subTest(reason):
                s = self.done(**kw)
                keep = self.dec(s, STATE_DONE="apply")
                self.assertIn(reason, keep)
                self.assertNotIn("state_close", s)
        s = self.done(state=self.state("PUSH", claims=["6634"]))
        self.assertEqual(self.dec(s, STATE_DONE="apply"), ["issue-unknown:#6634"])

    def test_an_error_in_the_state_gates_keeps_the_session(self):
        s = self.done()
        with mock.patch.object(reaper, "state_gates", side_effect=RuntimeError("boom")):
            self.assertEqual(self.dec(s, STATE_DONE="apply"), ["issue-unknown:#6634"])
        self.assertEqual((s["state_error"], "state_close" in s, "state_shadow" in s), ("RuntimeError: boom", False, False))
        self.assertIn("state error: RuntimeError: boom", reaper.report_line(dict(s, descendants=0), ["claim-unknown"], "x"))
        s = self.done(state={"state": "DONE", "claims": "garbage"})
        self.assertEqual(self.dec(s, STATE_DONE="apply"), ["issue-unknown:#6634"])  # a malformed state record
        self.assertNotIn("state_close", s)


class Rounds(unittest.TestCase):
    """shadow_rounds(): only the live config at APPLY=1 with its own threshold counts, 25+ min apart, per source."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text("APPLY=1\nSTATE_DONE=shadow\nORACLE_NOT_MINE=shadow\n")
        self.sdir = self.tmp / "state"
        self.sdir.mkdir()
        patcher = mock.patch.object(reaper, "CONFIG", self.live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, at, sids=("a1",), source="state_shadow", config=None, status_at=1, override=False):
        conf = config or self.live
        seen = []
        for sid in sids:
            s = session(sid=sid, tmux=f"t-{sid}", status_at=status_at)
            s.update({"state_shadow": "STATE_DONE"} if source == "state_shadow" else {source: {"1": "x"}})
            seen.append((s, ["claim-unknown"], "would-close"))
        return reaper.shadow_rounds(reaper.load_config(conf), str(conf), seen, self.sdir, at, override)

    def counter(self, config=None):
        path = reaper.rounds_path(self.sdir, config or self.live)
        return json.loads(path.read_text()) if path.exists() else None

    def test_same_instant_rounds_do_not_count(self):
        self.sweep(NOW, ("a1", "a2", "a3"))
        for _ in range(6):
            lines = self.sweep(NOW, ("a1", "a2", "a3"))
        self.assertEqual(lines, ["- no shadow round counted: 0 min since the last counted round (needs 25)"])
        lines = self.sweep(NOW + 10 * 60, ("a1", "a2", "a3"))  # a close round: 10 min later
        self.assertEqual(lines, ["- no shadow round counted: 10 min since the last counted round (needs 25)"])
        data = self.counter()
        self.assertEqual((data["STATE_DONE"].get("streak", 0), data["_last_round_at"]), (0, NOW))
        self.assertNotIn("STATE_DONE=apply", self.live.read_text())

    def test_five_spaced_clean_rounds_over_three_sessions_flip_their_own_source_once(self):
        lines = []
        for i in range(6):
            lines = self.sweep(NOW + i * 1800, (f"a{i % 3}",))
        self.assertEqual([x for x in lines if x.startswith("- FLIP")], [f"- FLIP: STATE_DONE=apply written to {self.live} "
                                                                        "after 5 clean rounds"])
        self.assertEqual(reaper.load_config(self.live)["STATE_DONE"], "apply")
        self.assertEqual(reaper.load_config(self.live)["ORACLE_NOT_MINE"], "shadow")  # the other sources are their own
        data = self.counter()
        self.assertEqual((data["STATE_DONE"]["streak"], data["STATE_DONE"]["sessions"]), (5, ["a0", "a1", "a2"]))
        # stima-api#11279: a source with no candidate counts its quiet rounds, but has verified no session, so it never flips
        self.assertEqual((data["ORACLE_NOT_MINE"].get("streak", 0), data["ORACLE_NOT_MINE"].get("sessions", [])), (5, []))
        self.assertEqual(reaper.load_config(self.live)["ORACLE_NOT_MINE"], "shadow")
        self.sweep(NOW + 7 * 1800, ("a0",))
        self.assertEqual(self.live.read_text().count("STATE_DONE=apply"), 1)  # written once

    def test_a_streak_of_one_session_never_flips(self):
        for i in range(8):
            lines = self.sweep(NOW + i * 1800, ("a1",))
        self.assertNotIn("STATE_DONE=apply", self.live.read_text())
        self.assertIn("7/5 clean rounds, 1 distinct sessions (needs 3)", lines[0])

    def test_each_source_counts_only_its_own_candidates(self):
        # finding 9: the #7001 trial's candidates advance ORACLE_NOT_MINE, never STATE_DONE, and the other way round
        for i in range(6):
            self.sweep(NOW + i * 1800, (f"o{i % 3}",), source="oracle_not_mine_shadow")
        cfg = reaper.load_config(self.live)
        # stima-api#12383: the not-mine path counts its own rounds and sessions, and is promoted by a pull request only
        self.assertEqual((cfg["ORACLE_NOT_MINE"], cfg["STATE_DONE"]), ("shadow", "shadow"))
        data = self.counter()
        self.assertGreaterEqual(data["ORACLE_NOT_MINE"]["streak"], 5)
        self.assertEqual(sorted(data["ORACLE_NOT_MINE"]["sessions"]), ["o0", "o1", "o2"])
        self.assertEqual(data["STATE_DONE"].get("sessions", []), [])  # its own candidates only; #11279: quiet rounds count
        self.assertNotIn("NOCLAIM_DONE", data)  # #7079: the claim-less inbox source is gone

    def test_a_miss_resets_the_streak_and_its_sessions(self):
        for i in range(4):
            self.sweep(NOW + i * 1800, (f"a{i % 3}", "m1"))
        self.sweep(NOW + 4 * 1800, ("a1", "m1"), status_at=2)  # used after it was called finished
        data = self.counter()["STATE_DONE"]
        self.assertEqual((data["streak"], data["sessions"], len(data["misses"])), (0, [], 1))

    def test_a_copied_config_advances_nothing_and_never_writes_apply(self):
        copy = self.tmp / "copy.conf"
        copy.write_text(self.live.read_text())
        before = self.live.read_text()
        for i in range(8):
            lines = self.sweep(NOW + i * 1800, (f"a{i % 3}",), config=copy)
        self.assertEqual(lines, [f"- no shadow round counted: {copy} is not the live config {self.live}"])
        self.assertEqual((copy.read_text(), self.live.read_text()), (before, before))
        self.assertEqual(list(self.sdir.iterdir()), [])  # no counter, live or keyed by the copy
        self.assertNotEqual(reaper.rounds_path(self.sdir, copy), reaper.rounds_path(self.sdir, self.live))

    def test_apply_0_and_an_idle_override_never_count(self):
        self.live.write_text("APPLY=0\nSTATE_DONE=shadow\n")
        for i in range(8):
            lines = self.sweep(NOW + i * 1800, (f"a{i % 3}",))
        self.assertEqual(lines, ["- no shadow round counted: APPLY is not 1"])
        self.assertNotIn("STATE_DONE=apply", self.live.read_text())
        self.live.write_text("APPLY=1\nSTATE_DONE=shadow\n")
        for i in range(8):
            lines = self.sweep(NOW + i * 1800, (f"a{i % 3}",), override=True)
        self.assertEqual(lines, ["- no shadow round counted: --idle-minutes overrides the threshold"])
        self.assertEqual(list(self.sdir.iterdir()), [])


class Main(unittest.TestCase):
    """main(): which run writes the live sessions.json and the live counter."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live_file = self.tmp / "live" / "sessions.json"
        self.live = self.tmp / "session-reaper.conf"
        base = (f"REPORT={self.tmp / 'report.md'}\nCC_NEVER_KILL_PIDS=\nDONE_INBOX=\n"
                f"REAPED_DIR={self.tmp / 'reaped'}\nCLOSED_LOG={self.tmp / 'closed.md'}\n"
                "DEAD_CLAIMS=off\nBARE_TMUX=off\n"  # a live config would post to GitHub (#7527) and close the host's tmux
                "STATE_DONE=shadow\n")  # a shadow path, so a live round has a counter to write (stima-api#12453)
        self.live.write_text(base + "APPLY=1\n")
        self.copy = self.tmp / "copy.conf"
        self.copy.write_text(base + f"APPLY=0\nSTATE_DIR={self.tmp / 'preview'}\n")
        self.bare_copy = self.tmp / "bare.conf"
        self.bare_copy.write_text(base + "APPLY=0\n")

    def run_main(self, *argv, state_fails=False):
        s = session(last_text="all good", fg=True, file=str(self.tmp / "x.json"), start="A", pane="%1")
        patches = [mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "CONFIG", self.live),
                   mock.patch.object(reaper, "gather", return_value=[s]),
                   mock.patch.object(reaper, "reap", side_effect=AssertionError("a test run never reaps")),
                   mock.patch.object(reaper, "recover_exiting", return_value=[]),
                   mock.patch.object(reaper, "alert"), mock.patch.object(reaper, "oracle_claims", return_value=[]),
                   mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "", ss.ENV_FILE: str(self.live_file)})]
        if state_fails:
            patches.append(mock.patch.object(reaper, "produce_state", side_effect=RuntimeError("no state")))
        for p in patches:
            p.start()
        try:
            rc = reaper.main(list(argv))
        finally:
            for p in reversed(patches):
                p.stop()
        # main() leaves its lock file to the collector, and a raised side_effect keeps main's frame alive through its
        # traceback: drop the patches and collect, so the next run does not find the lock held
        del patches, p
        gc.collect()
        return rc, (self.tmp / "report.md").read_text()

    def live_counter(self):
        return reaper.rounds_path(self.tmp / ".cc-reaper" / "state", self.live)

    def test_the_live_run_writes_the_live_file_and_counts_a_round(self):
        rc, report = self.run_main("--config", str(self.live))
        self.assertEqual(rc, 0)
        doc = ss.read(self.live_file, time.time())
        self.assertEqual([(x["sid"], x["state"]) for x in doc["sessions"]], [("sid-1", "DONE")])
        self.assertIn("| work | `sid-1` | interactive | idle 90m | DONE | no claim, idle 90>=60min |", report)
        self.assertIn("- STATE_DONE=shadow: 0/5 clean rounds", report)
        self.assertTrue(self.live_counter().exists())

    def test_a_preview_leaves_the_live_file_and_the_live_counter_alone(self):
        rc, report = self.run_main("--config", str(self.copy))
        self.assertEqual(rc, 0)
        self.assertFalse(self.live_file.exists())
        self.assertFalse(self.live_counter().exists())
        self.assertFalse(reaper.rounds_path(self.tmp / "preview", self.copy).exists())
        own = ss.read(self.tmp / "preview" / "sessions.json", time.time())
        self.assertEqual([x["sid"] for x in own["sessions"]], ["sid-1"])
        self.assertIn(f"- no shadow round counted: {self.copy} is not the live config", report)
        # a copy with no STATE_DIR of its own writes no sessions.json anywhere
        rc, report = self.run_main("--config", str(self.bare_copy))
        self.assertFalse(self.live_file.exists())
        self.assertFalse((self.tmp / ".cc-reaper" / "state" / "sessions.json").exists())
        self.assertIn("sessions.json not written", report)
        # the live config with a threshold override is not the live run either
        rc, report = self.run_main("--config", str(self.live), "--idle-minutes", "5")
        self.assertFalse(self.live_file.exists())
        self.assertFalse(self.live_counter().exists())
        self.assertIn("- no shadow round counted: --idle-minutes overrides the threshold", report)

    def test_a_failed_state_counts_no_round(self):
        rc, report = self.run_main("--config", str(self.live), state_fails=True)
        self.assertEqual(rc, 1)  # a failure in the report
        self.assertIn("session state: RuntimeError: no state", report)
        self.assertFalse(self.live_counter().exists())
        self.assertFalse(self.live_file.exists())
        with mock.patch.object(reaper, "load_session_state", return_value=(None, "ImportError: x")):
            rc, report = self.run_main("--config", str(self.live))
        self.assertIn("session_state unavailable (ImportError: x)", report)
        self.assertFalse(self.live_counter().exists())


if __name__ == "__main__":
    unittest.main()
