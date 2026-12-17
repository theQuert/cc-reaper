#!/usr/bin/env python3
"""stima-api#12205: the reaper closed autoscale-7981 (b7fc0706) at 2026-12-06T10:44:48Z on its branch claim #7981, a
step the infra session (517935b1) holds, while the oracle named it claimant of #12165 by a claim comment, with a
check-by pending at 13:45Z. The reaper never asked about #12165. These replay that record: the session is kept, it
closes once #12165 is closed, and a close that leaves a card open names its next owner and an ETA on the card.
Run: python3 tests/test_session_reaper_incident_12205.py"""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "shell" / "session-reaper.py"
spec = importlib.util.spec_from_file_location("session_reaper_12205", SOURCE)
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)
reaper.ROSTER = Path("/nonexistent/cc-reaper-test/roster.json")  # never the live daemon roster

REPO = "theQuert/stima-api"
SID = "b7fc0706-e8bb-46b0-829e-8999a0b92b08"
INFRA = "517935b1-70a9-4330-9a97-9d4feb48fa88"
NOW = reaper.calendar.timegm((2026, 12, 6, 10, 44, 48, 0, 0, 0))  # the close
# the live session-reaper.conf of the close, less the paths
CFG = dict(reaper.DEFAULTS, IDLE_MINUTES="60", CHECKBY_REPO=REPO, DISPATCH_FILE="", NEVER_CLOSE="", DONE_GRACE="shadow",
           PROTECT="ops-dispatch anyfast* workflow-audit", WAITING_EXTRA="等 ?Leo|Leo 決定|Leo 確認|Leo 本人")
# The cached brief the reaper judged #7981 on at the close (~/.cc-reaper/state/oracle-brief, read 10:44:48Z), trimmed:
# an owner line under a `-> wait` header, so classify_claim() reads the claim `ended` (`not its step`).
BRIEF_7981 = (
    "delivery #7981: serving-verified (backend) -> wait check-by  [9819d94f88558eab]\n"
    "  wake: 2026-12-06T12:00:00Z: check-by 2026-12-06T12:00:00Z window: the b16m testbed window\n"
    f"  held: claude session {INFRA} (infra) holds this issue while it lives; claude session {SID} (autoscale-7981) "
    "posted a claim and is refused: take another board item, or the holder posts `Released by <harness> session <id>`\n"
    "  owner: tech.stima.stranded-step-dispatcher wakes it; no watcher needed, and the session may end\n"
    "  judge: none (the session is woken)\n"
    "board: 本地推算 進度 85% (留言) 階段 wait check-by")
JSON_7981 = {"state": "open", "claimant": {"session": INFRA, "name": "infra", "harness": "claude"},
             "pending_check_by": "2026-12-06T12:00:00Z", "due_check": ""}
# `delivery_state.py 12165 --json` at the close: b7fc0706 claimant (comment 09:38Z), its check-by due 13:45Z
JSON_12165 = {"state": "open", "claimant": {"session": SID, "name": "autoscale-7981", "harness": "claude"},
              "pending_check_by": "2026-12-06T13:45:00Z", "due_check": ""}
CLEARED_CLOSED = dict(JSON_12165, state="closed", pending_check_by="", due_check="")
# #12165's step ended while the card stays open: its owner wakes it, no check-by
BRIEF_12165_ENDED = ("delivery #12165: claimed -> wait b9-teardown  [d]\n"
                     "  owner: the b9 driver wakes it; no watcher needed, and the session may end")
# the reply the transcript ended on (~/handoffs/reaped/autoscale-7981.json, last_text tail): no SESSION-DONE line
LAST_TEXT = (
    "兩張卡現在都在等外部事件，這個 session 沒有可以先做的步驟。\n\n"
    "- **#12165（b9 壓測子卡）：** 認領這張卡（comment 7455257769）。check-by 設在 13:45Z（comment 7455259708）。\n"
    "- **#7981：** PR #12192 還沒合併，auto-merge 綁在 f1e1c5725c，等 merge-gate 過。\n\n"
    "- #7981：等 PR #12192 auto-merge 合併，負責人 GitHub auto-merge\n"
    "- #12165：等 b9 拆除後做驗收對應，負責人 b9 driver（約 13:36Z），之後由本 session 接手")
DONE_TEXT = LAST_TEXT + "\n\nSESSION-DONE: #7981 infra 的; #12165 等 b9 driver，check-by 13:45Z 由 dispatcher 叫醒"
CLAIM_7981 = {"createdAt": "2026-12-05T12:51:49Z",
              "body": f"Claimed by Claude Code session {SID} (autoscale-7981)"}
RELEASE_7981 = {"createdAt": "2026-12-06T10:00:00Z", "body": f"Released by autoscale-7981 session {SID} (handed back)"}


def session(**kw):
    s = {"tmux": "autoscale-7981", "name": "autoscale-7981", "sid": SID, "status": "idle", "idle_min": 66.3,
         "bg_shells": [], "loop": False, "crons": 0, "scheduled": False, "asking": False, "last_text": LAST_TEXT,
         "text_at": 2, "prompt_at": 1, "claims": [(REPO, "7981")], "other_sids": [INFRA], "cwd": "/w/stima-api",
         "owned": [{"path": Path("/w/claude-7981-autoscale-apply"), "repo": "/w/stima-api", "branch": "claude/7981-autoscale-apply"},
                   {"path": Path("/w/claude-7981-scale-down-guard"), "repo": "/w/stima-api", "branch": "claude-7981-scale-down-guard"}],
         "state": {"state": "DONE", "claims": [{"issue": 7981, "repo": REPO, "source": "branch",
                                                "oracle_step": "wait check-by", "mine": False}]}}
    s.update(kw)
    return s


class Incident(unittest.TestCase):
    def decide(self, j12165=JSON_12165, brief12165=None, search=(0, "false 1\n12165"), brief7981=BRIEF_7981, **kw):
        """decide() on the record, with the only GitHub reads stubbed: the sid search (`run`), the oracle's briefs and
        --json, #7981's state and comments. Returns (keep, session, searches)."""
        cfg = dict(CFG, **{k: kw.pop(k) for k in list(kw) if k.isupper()})
        s = session(**kw)
        briefs = {"7981": brief7981, "12165": brief12165}
        js = {"7981": JSON_7981, "12165": j12165}
        with mock.patch.object(reaper, "run", return_value=search) as run, \
             mock.patch.object(reaper, "indexed_checkbys", return_value=set()), \
             mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: briefs.get(str(n))), \
             mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: js.get(str(n))), \
             mock.patch.object(reaper, "checkby_state", side_effect=lambda r, n, c: self.fail(f"#{n}: ended, never asked")), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "issue_comments", return_value=[CLAIM_7981, RELEASE_7981]), \
             mock.patch.object(reaper, "shadow_verdict", return_value={"blocked": []}), \
             mock.patch.object(reaper, "worktree_state", return_value=[]):
            keep = reaper.decide(s, cfg, NOW)
        searches = [c.args[0] for c in run.call_args_list if c.args[0][:5] == ["gh", "api", "-X", "GET", "search/issues"]]
        return keep, s, searches

    def test_the_record_at_the_close_is_kept_by_its_comment_only_claim(self):
        # the path that closed it: no SESSION-DONE line, so _decide()'s claim loop, which read #7981 only
        for mode in ("shadow", "apply"):
            with self.subTest(STATE_DONE=mode):
                keep, s, searches = self.decide(STATE_DONE=mode)
                self.assertEqual(keep, ["check-by-open"])
                self.assertEqual(s["claim_marks"], ["#7981:ended"])  # #7981 alone would have closed it
                self.assertEqual(len(searches), 1)  # one search for the sid, however many trials decide() runs
                self.assertIn(f"q=repo:{REPO} is:issue is:open {SID[:8]} in:comments", searches[0])
                self.assertNotIn("state_close", s)
        self.assertEqual(s["state_held"], "held-check-by")  # STATE_DONE=apply cannot release the held card

    def test_with_a_session_done_line_it_is_kept_too(self):
        # the brief's variant: a SESSION-DONE line and a branch claim (#7981, released) hid held_checkbys()
        keep, s, _ = self.decide(last_text=DONE_TEXT)
        self.assertEqual(keep, ["check-by-open"])

    def test_a_search_that_fails_keeps_it(self):
        for search in ((1, ""), (0, "true 1\n12165")):
            with self.subTest(search=search):
                self.assertEqual(self.decide(search=search)[0], ["check-by-unknown"])
                self.assertEqual(self.decide(search=search, last_text=DONE_TEXT)[0], ["check-by-unknown"])

    def test_once_12165_is_closed_with_its_check_by_cleared_it_closes(self):
        for text in (LAST_TEXT, DONE_TEXT):
            with self.subTest(done=text is DONE_TEXT):
                keep, s, _ = self.decide(j12165=CLEARED_CLOSED, last_text=text)
                self.assertEqual(keep, [])
                self.assertEqual(s["held_cards"], {})
                self.assertEqual(reaper.close_claims(s, CFG), ([(REPO, "7981")], {}))

    def test_a_held_card_without_a_check_by_keeps_it_while_its_step_is_not_ended(self):
        clear = dict(JSON_12165, pending_check_by="")
        self.assertEqual(self.decide(j12165=clear)[0], ["held-unknown:#12165"])  # no brief: unknown
        self.assertEqual(self.decide(j12165=clear, last_text=DONE_TEXT)[0], ["held-unknown:#12165"])
        keep, s, _ = self.decide(j12165=clear, brief12165=BRIEF_12165_ENDED)
        self.assertEqual(keep, [])
        self.assertEqual(s["held_cards"], {"12165": reaper.HELD_CARD_ENDED})


class Review(unittest.TestCase):
    """stima-api#12205 review: I2 (a held card's brief is re-read before a close), I3 (no search for a session
    another reason keeps; an unread held state keeps under STATE_DONE), N1 (an unread oracle names no owner)."""

    def test_confirm_close_rereads_a_held_cards_brief(self):
        asked = []
        s = session(held_cards={"12165": reaper.HELD_CARD_ENDED})
        with mock.patch.object(reaper, "fresh_brief", side_effect=lambda r, n, c, now: asked.append(str(n)) or "x"):
            reaper.refresh_briefs(s, CFG, NOW)
        self.assertIn("12165", asked)

    def test_a_session_another_reason_keeps_pays_no_search(self):
        own = ("delivery #7981: pr-open -> agent repair  [d]\n"
               f"  claimant: claude session {SID[:8]} (autoscale-7981); the step is that session's: hand it over")
        with mock.patch.object(reaper, "_read_brief", return_value=None):
            keep, s, searches = Incident.decide(self, brief7981=own)
        self.assertEqual(keep, ["owed-step:#7981"])
        self.assertEqual(searches, [])
        self.assertNotIn("held_states", s)

    def test_an_unread_held_state_keeps_under_state_done(self):
        s = session()
        with mock.patch.object(reaper, "oracle_brief", return_value=BRIEF_7981), \
             mock.patch.object(reaper, "shadow_verdict", return_value={"blocked": []}):
            self.assertEqual(reaper.state_gates(s, CFG, ["issue-unknown:#1"], NOW), "held-check-by")
            self.assertEqual(reaper.state_gates(dict(s, held_states=[]), CFG, ["issue-unknown:#1"], NOW), "")

    def test_an_unread_oracle_names_no_owner(self):
        line = "next owner: unknown (the oracle could not be read); ETA unknown"
        with mock.patch.object(reaper, "oracle_json", return_value=None):
            self.assertEqual(reaper.handoff_line((REPO, "12165"), SID, CFG, NOW, True), line)
        with mock.patch.object(reaper, "oracle_json", return_value=JSON_12165):
            self.assertEqual(reaper.handoff_line(("theQuert/skills", "12165"), SID, CFG, NOW, True), line)


class CloseComment(unittest.TestCase):
    """A close that leaves a card open names the next owner and `ETA MM-DD HH:MM` (Asia/Taipei) on it, and keeps the
    claim of a card it holds by comment, so the stranded-step dispatcher resumes the same session id."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = dict(CFG, REAPED_DIR=str(self.d / "reaped"), CLOSED_LOG=str(self.d / "closed.md"))

    def close(self, s, js):
        claims, not_mine = reaper.close_claims(s, self.cfg)
        with mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: js.get(str(n))), \
             mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: {"7981": BRIEF_7981}.get(str(n))), \
             mock.patch.object(reaper, "has_marker", return_value=False), \
             mock.patch.object(reaper, "issue_comments", return_value=[]), \
             mock.patch.object(reaper, "comment", return_value=True) as comment:
            ok = reaper.finish_close(s["tmux"], SID, s["cwd"], claims, "x", "%388", "$388", True, self.cfg, NOW,
                                     40791, not_mine)
        self.assertTrue(ok)
        return {c.args[0][1]: c.args[1] for c in comment.call_args_list}

    def test_a_held_card_gets_the_dispatcher_and_an_eta_and_keeps_its_claim(self):
        s = session(held_cards={"12165": reaper.HELD_CARD_ENDED})
        clear = dict(JSON_12165, pending_check_by="")
        bodies = self.close(s, {"7981": JSON_7981, "12165": clear})
        body = bodies["12165"]
        self.assertNotRegex(body.splitlines()[0], r"(?i)^[ \t*_]*(released|claimed) by\b")  # never a release
        self.assertIn("stranded-step-dispatcher.py", body)
        self.assertIn(f"resuming session `{SID}` at the card's next step", body)
        self.assertRegex(body, r"ETA \d\d-\d\d \d\d:\d\d \(Asia/Taipei\)")
        self.assertIn("ETA 12-06 19:14 (Asia/Taipei)", body)  # no check-by: now (10:44:48Z) + 30 min, in UTC+8
        # #7981 (another session's step) is released as before, and names that session and its check-by
        rel = bodies["7981"]
        self.assertTrue(rel.startswith(f"Released by autoscale-7981 session {SID}"))
        self.assertIn(f"next owner: session `{INFRA}`, the oracle's claimant; ETA 12-06 20:00 (Asia/Taipei)", rel)
        self.assertFalse(reaper.CHECKBY_STAMP_RE.search(reaper.INLINE_CODE_RE.sub("", reaper._outside_code(body))))

    def test_the_eta_is_the_cards_next_check_by(self):
        s = session(claims=[], held_cards={"12165": reaper.HELD_CARD_ENDED})
        bodies = self.close(s, {"12165": dict(JSON_12165, pending_check_by="2026-12-06T13:45:00Z")})
        self.assertIn("ETA 12-06 21:45 (Asia/Taipei)", bodies["12165"])

    def test_a_closed_card_gets_no_owner_line(self):
        s = session()
        bodies = self.close(s, {"7981": dict(JSON_7981, state="closed")})
        self.assertNotIn("next owner:", bodies["7981"])

    def test_the_record_carries_the_held_card_for_recovery(self):
        s = session(held_cards={"12165": reaper.HELD_CARD_ENDED}, pid=40791, start="t0", pane="%388")
        rec = json.loads(reaper.write_record(s, self.cfg, NOW, "exiting").read_text())
        self.assertEqual(rec["claims"], [f"{REPO}#7981", f"{REPO}#12165"])
        self.assertEqual(rec["oracle_not_mine"], {"12165": reaper.HELD_CARD_ENDED})

    def test_decide_then_close_end_to_end(self):
        # #12165 open, its step ended and no check-by: the session closes, #12165 is commented on, never released
        clear = dict(JSON_12165, pending_check_by="")
        keep, s, _ = Incident.decide(self, j12165=clear, brief12165=BRIEF_12165_ENDED)
        self.assertEqual(keep, [])
        bodies = self.close(s, {"7981": JSON_7981, "12165": clear})
        self.assertEqual(sorted(bodies), ["12165", "7981"])
        self.assertTrue(re.search(r"next owner: the stranded-step dispatcher .*resuming session `" + SID, bodies["12165"]))



# ---------- stima-api#12377 part 4: a held card whose only check-by is the session's own, still ahead ----------
# A session with no branch claim that said SESSION-DONE and holds a card by claim comment, with a check-by it posted
# itself, is not kept by that wait (the not-mine rule of stima-api#7001, applied by held_gate() as claim_class() applies
# it to a branch claim). Live case: tmux kaka-10669 (b4833d08), done 2026-12-07T13:19Z, holding #11093, own check-by
# 2026-12-08T06:00Z; the report read `keep | check-by-open, state DONE held: no-claim`. With DONE_RELEASE=shadow too, ORACLE_NOT_MINE=shadow reports
# `would-close: oracle:not-mine` and closes nothing; `apply` closes with a not-mine comment and never releases the card.
HW_SID = "b4833d08-1111-2222-3333-444455556666"
HW_OTHER = "9f8e7d6c-1111-2222-3333-444455556666"
HW_NOW = reaper.calendar.timegm((2026, 12, 7, 15, 0, 0, 0, 0, 0))
HW_CFG = dict(reaper.DEFAULTS, IDLE_MINUTES="60", CHECKBY_REPO=REPO, DISPATCH_FILE="", NEVER_CLOSE="", DONE_GRACE="shadow",
              PROTECT="", STATE_DONE="shadow", DONE_RELEASE="shadow")
HW_DUE = "2026-12-08T06:00:00Z"
HW_PAST = "2026-12-07T08:00:00Z"


def wait_brief(num, due=HW_DUE):
    return (f"delivery #{num}: claimed -> wait check-by  [d]\n  wake: {due}: check-by {due}\n"
            f"  check-by scheduled for {due}; the stranded-step dispatcher wakes the session then: end the turn.")


HW_CLAIM = {"createdAt": "2026-12-07T10:00:00Z", "body": f"Claimed by claude session {HW_SID[:8]} (kaka-10669)"}
HW_CHECK = {"createdAt": "2026-12-07T13:10:00Z", "body": f"check-by {HW_DUE}: the window pass-when: green on-fail: repair"}
HW_CHECK_BEFORE_CLAIM = dict(HW_CHECK, createdAt="2026-12-07T09:00:00Z")  # a former owner's, older than this session's claim
HW_MINE = {"state": "open", "claimant": {"session": HW_SID[:8], "name": "kaka-10669", "harness": "claude"},
        "pending_check_by": HW_DUE, "due_check": ""}
HW_DONE_TEXT = "兩張卡都在等外部事件。\n\nSESSION-DONE: #11093 waits on its own check-by 12-08T06:00Z"


def hw_session(**kw):
    s = {"tmux": "kaka-10669", "name": "kaka-10669", "sid": HW_SID, "status": "idle", "idle_min": 340, "bg_shells": [],
         "loop": False, "crons": 0, "scheduled": False, "asking": False, "last_text": HW_DONE_TEXT, "text_at": 2,
         "prompt_at": 1, "claims": [], "owned": [], "other_sids": [], "cwd": "/w/stima-api", "pid": 41, "descendants": 0}
    s.update(kw)
    return s


class HeldWait(unittest.TestCase):
    def decide(self, cards=("11093",), briefs=None, js=None, comments=None, mode="apply", wt=(), **kw):
        """decide() with the only reads stubbed: the sid search, each card's brief, --json and comments."""
        cfg = dict(HW_CFG, ORACLE_NOT_MINE=mode, **{k: kw.pop(k) for k in list(kw) if k.isupper()})
        s = hw_session(**kw)
        briefs = briefs if briefs is not None else {n: wait_brief(n) for n in cards}
        jsons = {n: dict(HW_MINE) for n in cards} if js is None else js
        comments = comments if comments is not None else {n: [HW_CLAIM, HW_CHECK] for n in cards}
        search = (0, f"false {len(cards)}\n" + "\n".join(cards))
        with mock.patch.object(reaper, "run", return_value=search), \
             mock.patch.object(reaper, "indexed_checkbys", return_value=set()), \
             mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: briefs.get(str(n))), \
             mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: jsons.get(str(n))), \
             mock.patch.object(reaper, "issue_comments", side_effect=lambda r, n, c=None: comments.get(str(n))), \
             mock.patch.object(reaper, "checkby_state", side_effect=lambda r, n, c: self.fail(f"#{n}: no branch claim")), \
             mock.patch.object(reaper, "issue_state", return_value="OPEN"), \
             mock.patch.object(reaper, "shadow_verdict", return_value={"blocked": []}), \
             mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: list(wt)), \
             mock.patch.object(reaper, "transcript_path", return_value=Path("/x/t.jsonl")):  # a reply to read (#12453)
            keep = reaper.decide(s, cfg, HW_NOW)
        return keep, s

    def test_shadow_keeps_it_and_names_the_held_card(self):
        keep, s = self.decide(mode="shadow")
        self.assertEqual(keep, ["check-by-open"])
        self.assertEqual(list(s["oracle_not_mine_shadow"]), ["11093"])
        self.assertIn(f"wait check-by {HW_DUE}", s["oracle_not_mine_shadow"]["11093"])
        self.assertNotIn("error", " ".join(k for k in s if k.endswith("_error")))
        row = reaper.report_line(s, keep, "keep")
        self.assertIn("would-close: oracle:not-mine #11093", row)
        self.assertIn("(shadow)", row)

    def test_apply_closes_it_and_the_card_is_a_held_card(self):
        keep, s = self.decide(mode="apply")
        self.assertEqual(keep, [])
        self.assertEqual(list(s["held_cards"]), ["11093"])
        self.assertEqual(reaper.close_claims(s, HW_CFG)[0], [(REPO, "11093")])
        self.assertIn("11093", reaper.close_claims(s, HW_CFG)[1])

    def test_a_close_comments_not_mine_and_never_releases(self):
        _, s = self.decide(mode="apply")
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        cfg = dict(HW_CFG, REAPED_DIR=str(d / "reaped"), CLOSED_LOG=str(d / "closed.md"))
        claims, not_mine = reaper.close_claims(s, cfg)
        with mock.patch.object(reaper, "oracle_json", return_value=HW_MINE), \
             mock.patch.object(reaper, "has_marker", side_effect=AssertionError("a release was looked for")), \
             mock.patch.object(reaper, "issue_comments", return_value=[]), \
             mock.patch.object(reaper, "comment", return_value=True) as comment:
            ok = reaper.finish_close(s["tmux"], HW_SID, s["cwd"], claims, "x", "%1", "$1", True, cfg, HW_NOW, 41, not_mine)
        self.assertTrue(ok)
        self.assertEqual([c.args[0] for c in comment.call_args_list], [(REPO, "11093")])
        body = comment.call_args_list[0].args[1]
        self.assertIn("session-reaper-notmine:" + HW_SID, body)
        self.assertNotRegex(body, r"(?im)^[ \t*_]*(released|claimed) by\b")

    def test_shadow_for_both_paths_closes_nothing(self):
        keep, s = self.decide(mode="shadow")
        self.assertTrue(keep)
        self.assertFalse(s["held_cards"])  # nothing is commented on or closed
        self.assertNotIn("state_close", s)

    def test_an_owner_line_wait_on_another_sessions_check_by_keeps_it(self):
        # stima-api#12383, the reproduction of #12377 part 4: the oracle's owner line under `-> wait` reads `ended` in
        # classify_claim(), but the pending check-by was posted before this session's claim (not its own)
        owner = {"11093": "delivery #11093: claimed -> wait check-by  [d]\n  wake: " + HW_DUE + ": check-by " + HW_DUE
                 + "\n  owner: tech.stima.stranded-step-dispatcher wakes it; no watcher needed, and the session may end"}
        self.assertEqual(reaper.classify_claim(owner["11093"], HW_SID, HW_NOW)[0], "ended")
        for comments in ([HW_CHECK_BEFORE_CLAIM, HW_CLAIM], [HW_CLAIM, HW_CHECK]):
            with self.subTest(comments=comments):
                keep, s = self.decide(briefs=owner, comments={"11093": comments})
                self.assertEqual(keep, ["check-by-open"])
                self.assertFalse(s["held_cards"])
                self.assertFalse(s.get("oracle_not_mine"))

    def test_an_owner_line_wait_on_an_open_card_does_not_end_the_reads_early(self):
        owner = "delivery #11093: claimed -> wait x  [d]\n  owner: the b9 driver wakes it; no watcher needed, and the session may end"
        keep, s = self.decide(cards=("11093", "11094"), briefs={"11093": owner, "11094": wait_brief("11094")})
        self.assertEqual(keep, ["check-by-open"])
        self.assertNotIn("11093", s["held_cards"])

    def test_a_check_by_posted_before_its_claim_keeps_it(self):
        keep, s = self.decide(comments={"11093": [HW_CHECK_BEFORE_CLAIM, HW_CLAIM]})
        self.assertEqual(keep, ["check-by-open"])
        self.assertFalse(s["held_cards"])

    def test_a_pending_check_by_that_is_not_the_one_the_brief_names_keeps_it(self):
        keep, _ = self.decide(js={"11093": dict(HW_MINE, pending_check_by="2026-12-08T09:00:00Z")})
        self.assertEqual(keep, ["check-by-open"])

    def test_a_claimant_that_is_another_session_is_not_held(self):
        # not a held card at all: the oracle names someone else, so nothing here keeps or closes on it
        other = dict(HW_MINE, claimant={"session": HW_OTHER[:8], "name": "x", "harness": "claude"})
        keep, s = self.decide(js={"11093": other})
        self.assertEqual(keep, [])
        self.assertFalse(s["held_cards"])

    def test_a_check_by_already_due_keeps_it(self):
        due = dict(HW_MINE, pending_check_by=HW_PAST, due_check=HW_PAST)
        keep, s = self.decide(js={"11093": due}, briefs={"11093": wait_brief("11093", HW_PAST)},
                              comments={"11093": [HW_CLAIM, dict(HW_CHECK, body=f"check-by {HW_PAST}: x pass-when: y on-fail: z")]})
        self.assertEqual(keep, ["check-by-open"])
        self.assertFalse(s["held_cards"])

    def test_a_check_by_already_due_ends_the_reads_as_before(self):
        due = dict(HW_MINE, pending_check_by=HW_PAST, due_check=HW_PAST)
        asked = []
        js = {"11093": due, "11094": dict(HW_MINE)}
        with mock.patch.object(reaper, "run", return_value=(0, "false 2\n11093\n11094")),              mock.patch.object(reaper, "indexed_checkbys", return_value=set()),              mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: asked.append(n) or js[n]):
            states = reaper.held_checkbys(hw_session(), HW_CFG, at=HW_NOW)
        self.assertEqual((states, asked), (["OPEN"], ["11093"]))

    def test_a_brief_that_cannot_be_read_keeps_it(self):
        for briefs in ({"11093": None}, {}):
            with self.subTest(briefs=briefs):
                keep, s = self.decide(briefs=briefs)
                self.assertEqual(keep, ["check-by-open"])
                self.assertFalse(s["held_cards"])

    def test_an_oracle_that_cannot_be_read_keeps_it(self):
        keep, _ = self.decide(js={"11093": None})
        self.assertEqual(keep, ["check-by-unknown"])

    def test_a_second_held_card_with_a_check_by_not_its_own_keeps_it_in_either_order(self):
        for order in (("11093", "11094"), ("11094", "11093")):
            with self.subTest(order=order):
                comments = {"11093": [HW_CLAIM, HW_CHECK], "11094": [HW_CHECK_BEFORE_CLAIM, HW_CLAIM]}
                keep, s = self.decide(cards=order, comments=comments)
                self.assertEqual(keep, ["check-by-open"])
                self.assertNotIn("11094", s["held_cards"])

    def test_two_held_cards_with_their_own_check_bys_both_go_to_held_cards(self):
        keep, s = self.decide(cards=("11093", "11094"))
        self.assertEqual(keep, [])
        self.assertEqual(sorted(s["held_cards"]), ["11093", "11094"])

    def test_one_ended_open_card_does_not_hide_an_unknown_one(self):
        js = {"11093": dict(HW_MINE), "11094": None}
        keep, s = self.decide(cards=("11093", "11094"), js=js)
        self.assertEqual(keep, ["check-by-unknown"])

    def test_a_never_close_name_keeps_it(self):
        for mode in ("shadow", "apply"):
            with self.subTest(mode):
                keep, s = self.decide(mode=mode, NEVER_CLOSE="kaka*")
                self.assertEqual(keep, ["never-close:kaka-10669"])  # stima-api#12453 Q3: the name keeps it first
                self.assertFalse(s.get("oracle_not_mine_shadow"))
                self.assertFalse(s.get("held_cards"))

    def test_an_unpushed_worktree_keeps_it_as_before(self):
        wt = {"path": Path("/w/claude-11093-x"), "repo": "/w/stima-api", "branch": "claude/11093-x"}
        for mode in ("shadow", "apply"):
            with self.subTest(mode):
                keep, s = self.decide(mode=mode, owned=[wt], wt=["unpushed:claude/11093-x"])
                self.assertIn("unpushed:claude/11093-x", keep)
                self.assertFalse(s.get("oracle_not_mine_shadow"))

    def test_a_claimless_session_without_a_done_line_is_unchanged(self):
        keep, _ = self.decide(last_text="working on it", mode="apply")
        self.assertEqual(keep, ["claim-unknown"])

    def test_the_round_counter_counts_the_held_candidate(self):
        _, s = self.decide(mode="shadow")
        self.assertTrue(reaper._source_hit(s, "ORACLE_NOT_MINE"))


if __name__ == "__main__":
    unittest.main()
