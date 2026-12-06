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


if __name__ == "__main__":
    unittest.main()
