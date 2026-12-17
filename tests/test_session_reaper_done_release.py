#!/usr/bin/env python3
"""stima-api#12453: sessions past their own SESSION-DONE held 20-slot host capacity for hours.

A session that ended its last reply on `SESSION-DONE:`, holds no open claim and has no unsaved or running work was kept
by `waiting-keyword` or by `check-by-open` on a card it holds by comment, so every close path had no candidate and only
the `done-alive` alert printed. DONE_RELEASE (off | shadow | apply, default apply) closes it after DONE_RELEASE_MINUTES
idle once every unknown is ruled out and each open held card is proven its own wait: the held card is commented
not-mine, never released, so the dispatcher resumes the session at its check-by. Shadow evaluates exactly what apply
runs, and only a pull request promotes it. The name floor (`anyfast*`, `infra`, `relay-sop-*`) is closed to every path,
whatever NEVER_CLOSE says, and the cards of a tmux session it names are never released as dead claims.
Run: python3 -I -B tests/test_session_reaper_done_release.py"""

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


reaper = load("session_reaper_done_release", ROOT / "shell" / "session-reaper.py")
ss = load("session_state_done_release", ROOT / "shell" / "session_state.py")
reaper.ROSTER = Path("/nonexistent/cc-reaper-test/roster.json")  # never the live daemon roster

REPO = "theQuert/stima-api"
SID = "0f3c1d52-9a41-4d0b-8c1e-5b7a2e9f6d10"
NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
H = 3600
# the live conf of 2026-12-08: NEVER_CLOSE empty, every other path in shadow
LIVE = dict(reaper.DEFAULTS, IDLE_MINUTES="60", CHECKBY_REPO=REPO, DISPATCH_FILE="", NEVER_CLOSE="", PROTECT="",
            DONE_GRACE="shadow", STATE_DONE="shadow", ORACLE_NOT_MINE="shadow", DONE_RELEASE="shadow")
APPLY = dict(LIVE, DONE_RELEASE="apply")
DONE = "SESSION-DONE: #11371 shipped; its check-by wakes a session"
DUE = "2027-02-01T08:00:00Z"
JSON_HELD = {"state": "open", "claimant": {"session": SID, "name": "kaka-10669", "harness": "claude"},
             "pending_check_by": DUE, "due_check": ""}
JSON_HELD_CLEAR = dict(JSON_HELD, pending_check_by="")
JSON_HELD_DUE = dict(JSON_HELD, pending_check_by="", due_check="2027-01-10T00:00:00Z")
# Q2: its own check-by still ahead, and a check already due beside it (the session owes that check's result)
JSON_HELD_OWN_AND_DUE = dict(JSON_HELD, due_check="2027-01-10T00:00:00Z")


def own_wait(num="11371"):
    """The oracle's own `-> wait` on a check-by: with JSON_HELD and CLAIM, CHECK it is this session's own wait."""
    return (f"delivery #{num}: claimed -> wait check-by  [d]\n  wake: {DUE}: check-by {DUE}\n"
            f"  check-by scheduled for {DUE}; the stranded-step dispatcher wakes the session then: end the turn.")


def owed(num):
    return f"delivery #{num}: open -> agent  [d]\n  claimant: Claude Code session {SID}; the step is that session's"


# a person's reported stop: the oracle's `-> stop` header, its `(reported)` line and a `wake:` line
STOP = ("delivery #12000: open -> stop leo-review  [d]\n  stop: leo-review (reported)\n"
        "  wake: Leo replies on the issue")
BRIEF_LOOSE = (f"delivery #11371: serving-verified -> wait check-by  [d]\n"
               f"  check-by scheduled for {DUE}; the stranded-step dispatcher wakes the session then.")
CLAIM = {"createdAt": "2027-01-14T00:00:00Z", "body": f"Claimed by claude session {SID[:8]} (kaka-10669)"}
CHECK = {"createdAt": "2027-01-14T01:00:00Z", "body": f"check-by {DUE}: the window pass-when: green on-fail: repair"}
ORIGIN = ("git", "-C", "/w/stima-api", "remote", "get-url", "origin")
PR_LIST = ("gh", "pr", "list")
PR_HEAD = ("gh", "pr", "list", "-R", REPO, "--head")
PR_SEARCH = ("gh", "pr", "list", "-R", REPO, "--state", "open", "--search")


def session(**kw):
    s = {"kind": "interactive", "tmux": "kaka-10669", "name": "kaka-10669", "sid": SID, "pid": 11, "status": "idle",
         "status_at": 1, "idle_min": 836.0, "bg_shells": [], "loop": False, "crons": 0, "scheduled": False,
         "sub_active": 0, "asking": False, "last_text": "Everything is merged.\n\n" + DONE,
         "text_at": NOW - 836 * 60, "prompt_at": NOW - 900 * 60, "screen_tail": "", "claims": [], "owned": [],
         "other_sids": [], "cwd": "/w/x", "never_kill": [], "descendants": 0, "fg": True, "vim": False}
    s.update(kw)
    return s


def wt(name="claude-11371-x", branch="claude/11371-x"):
    return {"repo": Path("/w/stima-api"), "path": Path("/w") / name, "gitdir": Path("/g") / name,
            "marker": SID, "branch": branch}


class World:
    """decide() with GitHub and the filesystem answered from here: the sid search and every other command (`run`),
    each held card's oracle `--json`, brief and comments, every claimed card's state, the worktree checks and the
    transcript. By default #11371 is a held card whose check-by is this session's own wait, proven as #12383 asks."""

    def __init__(self, search=(0, "false 1\n11371"), held=JSON_HELD, card="CLOSED", worktree=(), transcript=True,
                 jsons=None, briefs=None, comments=None, gh=None, cwd=None, issues=None):
        self.search, self.card, self.worktree, self.transcript = search, card, list(worktree), transcript
        self.issues = dict(issues or {})  # issue states this run already read (_issue_cache), by number
        self.jsons = {"11371": held, **(jsons or {})}
        self.briefs = {"11371": own_wait(), **(briefs or {})}
        self.comments = {"11371": [CLAIM, CHECK], **(comments or {})}
        self.gh = gh or {}  # leading words of a command -> (rc, out); any other command fails
        self.cwd = cwd  # worktree_state() of a path that is not a claude-* worktree (the session's cwd)
        self.searches, self.calls, self.oracle_reads = [], [], []

    def run(self, cmd, timeout=30, cwd=None):
        self.calls.append(cmd)
        if cmd[:5] == ["gh", "api", "-X", "GET", "search/issues"]:
            self.searches.append(cmd)
            return self.search
        for head, answer in self.gh.items():
            if tuple(cmd[:len(head)]) == head:
                return answer
        return 1, ""

    def oracle_json(self, r, n, c):
        self.oracle_reads.append(str(n))
        return self.jsons.get(str(n))

    def worktree_state(self, w, c):
        if self.cwd is not None and not w["path"].name.startswith("claude-"):
            return list(self.cwd)
        return list(self.worktree)

    def __enter__(self):
        self.patches = [
            mock.patch.object(reaper, "run", side_effect=self.run),
            mock.patch.object(reaper, "indexed_checkbys", return_value=set()),
            mock.patch.object(reaper, "oracle_json", side_effect=self.oracle_json),
            mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: self.briefs.get(str(n))),
            mock.patch.object(reaper, "checkby_state", return_value="CLEAR"),
            mock.patch.object(reaper, "issue_state", side_effect=lambda r, n: self.issues.get(str(n), self.card)),
            mock.patch.dict(reaper._issue_cache, {(REPO, n): st for n, st in self.issues.items()}, clear=True),
            mock.patch.object(reaper, "issue_comments", side_effect=lambda r, n, c=None: self.comments.get(str(n), [])),
            mock.patch.object(reaper, "worktree_state", side_effect=self.worktree_state),
            mock.patch.object(reaper, "transcript_path", return_value=Path("/x/t.jsonl") if self.transcript else None),
            mock.patch.object(reaper, "refresh_briefs", return_value=[])]
        for p in self.patches:
            p.start()
        reaper._claim_cache.clear()
        reaper._comments_cache.clear()
        reaper._pr_cache.clear()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def decide(s, cfg=None, **world):
    with World(**world):
        return reaper.decide(s, cfg or dict(LIVE, DONE_RELEASE="shadow"), NOW)


def candidate(s):
    return bool(s.get("done_release_shadow") or s.get("done_release_close"))


class Candidates(unittest.TestCase):
    """The keeps a done session is released through, and what each mode does with them."""

    def test_a_done_session_whose_held_check_by_is_its_own_wait_is_a_candidate(self):
        s = session()
        keep = decide(s)
        self.assertEqual(keep, ["check-by-open"])
        self.assertEqual(s["done_release_shadow"]["overrode"], ["check-by-open"])
        self.assertEqual(list(s["done_release_shadow"]["cards"]), ["11371"])
        self.assertNotIn("done_release_close", s)

    def test_apply_clears_the_keeps_and_names_the_held_card_for_a_not_mine_comment(self):
        s = session()
        self.assertEqual(decide(s, APPLY), [])
        self.assertEqual(s["done_release_close"]["overrode"], ["check-by-open"])
        claims, not_mine = reaper.close_claims(s, LIVE)
        self.assertEqual(claims, [(REPO, "11371")])
        self.assertEqual(list(not_mine), ["11371"])
        self.assertIn(f"wait check-by {DUE}", not_mine["11371"])
        self.assertNotIn("done_release_shadow", s)

    def test_shadow_and_apply_reach_the_same_verdict(self):
        for world in ({}, {"held": JSON_HELD_DUE}, {"briefs": {"11371": owed("11371")}}, {"search": (1, "")},
                      {"cwd": ["uncommitted:x"]},
                      {"search": (0, "false 1\n12000"), "jsons": {"12000": JSON_HELD_CLEAR}, "briefs": {"12000": STOP}}):
            with self.subTest(world=world):
                a, b = session(), session()
                decide(a, **world)
                decide(b, APPLY, **world)
                self.assertEqual(bool(a.get("done_release_shadow")), bool(b.get("done_release_close")))
                self.assertEqual(a.get("done_release_held"), b.get("done_release_held"))

    def test_a_branch_claim_whose_card_is_closed_does_not_keep_it(self):
        for card in ("CLOSED", "MERGED"):
            with self.subTest(card=card):
                s = session(claims=[(REPO, "7981")], owned=[wt()])
                keep = decide(s, card=card)
                self.assertEqual(keep, ["check-by-open"])
                self.assertEqual(s["done_release_shadow"]["overrode"], ["check-by-open"])

    def test_a_released_branch_card_does_not_keep_it(self):
        released = [{"createdAt": "2026-12-07T00:00:00Z", "body": f"Claimed by Claude Code session {SID[:8]}"},
                    {"createdAt": "2026-12-07T01:00:00Z", "body": f"Released by kaka-10669 session {SID} (done)"}]
        s = session(claims=[(REPO, "7981")], owned=[wt()])
        self.assertEqual(decide(s, APPLY, card="OPEN", comments={"7981": released}), [])
        self.assertIn("done_release_close", s)

    def test_a_waiting_keyword_reply_naming_only_closed_or_merged_numbers_with_no_open_pull_request_is_a_candidate(self):
        # the reply states open work (`待 merge`) beside the keyword; the numbers it names read closed or merged in this
        # run's issue reads, and no pull request is open on its branch or among the ones the named numbers find
        text = "#7981 and PR #12990 are 待 merge by the release owner; the approval is theirs.\n\nSESSION-DONE: handed over"
        gh = {ORIGIN: (0, "git@github.com:theQuert/stima-api.git\n"), PR_LIST: (0, "")}
        for mode in ("shadow", "apply"):
            s = session(claims=[(REPO, "7981")], owned=[wt("claude-7981-x", "claude/7981-x")], last_text=text)
            with World(search=(0, "false 0"), gh=gh, issues={"7981": "CLOSED", "12990": "MERGED"}) as w:
                keep = reaper.decide(s, dict(LIVE, DONE_RELEASE=mode), NOW)
            self.assertEqual(keep, ["waiting-keyword"] if mode == "shadow" else [], mode)
            self.assertEqual(s.get("done_release_shadow") or s.get("done_release_close"),
                             {"overrode": ["waiting-keyword"], "cards": {}}, mode)
            self.assertEqual(sorted(c[c.index("--search") + 1] for c in w.calls if "--search" in c),
                             ["12990 in:title,body", "7981 in:title,body"])

    def test_the_grace_is_thirty_minutes(self):
        self.assertEqual(reaper.DEFAULTS["DONE_RELEASE_MINUTES"], "30")
        s = session(idle_min=29.0, text_at=NOW - 29 * 60)
        self.assertEqual(decide(s, APPLY), ["idle:29<60min"])
        self.assertEqual(s["done_release_held"], ["grace:29<30min"])

    def test_with_no_conf_line_a_candidate_closes_and_a_held_name_is_kept(self):
        # stima-api#12453: shadow by default, it never counted a round with a candidate, so it never closed one. Idle
        # 45 min: past the release's 30, under IDLE_MINUTES, so the not-mine close (also apply by default) is not asked
        cfg = dict(reaper.load_config(Path("/nonexistent/cc-reaper-test/session-reaper.conf")), DISPATCH_FILE="",
                   PROTECT="keep-*")
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        self.assertEqual(decide(s, cfg), [])
        self.assertEqual((s["done_release_close"]["overrode"], "done_release_shadow" in s), (["idle:45<60min"], False))
        for name, reason in (("keep-1", "protected"), ("uiux-1", "never-close:uiux-1"), ("infra", "never-close:infra")):
            with self.subTest(name):
                s = session(tmux=name, name=name, idle_min=45.0, text_at=NOW - 45 * 60)
                self.assertIn(reason, decide(s, cfg))
                self.assertFalse(candidate(s))

    def test_off_marks_nothing(self):
        s = session()
        self.assertEqual(decide(s, dict(LIVE, DONE_RELEASE="off")), ["check-by-open"])
        self.assertFalse(candidate(s))
        self.assertNotIn("done_release_held", s)

    def test_a_not_done_reply_or_one_prompted_since_is_no_candidate(self):
        for kw in ({"last_text": "Still looking at it."}, {"prompt_at": NOW - 10},
                   {"last_text": "see below\n\n" + DONE + "\n\nand one more thing"}):
            with self.subTest(kw=kw):
                s = session(**kw)
                decide(s)
                self.assertNotIn("done_release_shadow", s)

    def test_a_session_without_its_transcript_on_disk_is_no_candidate(self):
        s = session()
        self.assertEqual(decide(s, transcript=False), ["check-by-open"])
        self.assertNotIn("done_release_shadow", s)


class Unknowns(unittest.TestCase):
    """F1, F2: an unknown in the held read keeps the session, and so does a card the read did not reach."""

    def assertKept(self, s, why=None, **world):
        for mode in ("shadow", "apply"):
            t = dict(s)
            keep = decide(t, dict(LIVE, DONE_RELEASE=mode), **world)
            self.assertTrue(keep, mode)
            self.assertFalse(candidate(t), f"{mode}: {t.get('done_release_shadow') or t.get('done_release_close')}")
            if why:
                self.assertIn(why, " ".join(keep + (t.get("done_release_held") or [])), mode)

    def test_a_failed_or_incomplete_search_keeps_it(self):
        self.assertKept(session(), "check-by-unknown", search=(1, ""))
        self.assertKept(session(), "check-by-unknown", search=(0, "true 1\n11371"))
        self.assertKept(session(), "check-by-unknown", search=(0, "false 2\n11371"))  # the count does not match

    def test_an_unreadable_oracle_for_a_held_card_keeps_it(self):
        self.assertKept(session(), "check-by-unknown", held=None)
        self.assertKept(session(), "check-by-unknown", held={"state": "open", "claimant": {"session": SID}})

    def test_an_unreadable_card_after_an_own_wait_keeps_it(self):
        # #11371 is an own wait, so the read goes on; #12001 cannot be read
        self.assertKept(session(), "check-by-unknown", search=(0, "false 2\n11371\n12001"))
        self.assertKept(session(idle_min=45.0), "check-by-unknown", search=(0, "false 2\n11371\n12001"))

    def test_the_held_lookups_cap_keeps_it(self):
        nums = [str(20000 + i) for i in range(reaper.HELD_LOOKUPS + 1)]
        closed = {n: {"state": "closed"} for n in nums}
        search = (0, f"false {len(nums)}\n" + "\n".join(nums))
        self.assertKept(session(), "check-by-unknown", search=search, jsons=closed)
        self.assertKept(session(idle_min=45.0), "check-by-unknown", search=search, jsons=closed)

    def test_a_card_after_the_first_open_one_is_read_before_a_release(self):
        # the shadow read stops at #11371 (OPEN); #12000, a card whose agent step this session owes, comes after it
        world = {"search": (0, "false 2\n11371\n12000"), "jsons": {"12000": JSON_HELD_CLEAR},
                 "briefs": {"12000": owed("12000")}}
        self.assertKept(session(), "owed-step:#12000", **world)
        s = session()
        decide(s, APPLY, **world)
        self.assertNotIn("12000", s.get("held_cards") or {})
        # and in the other order the owed card is read first
        self.assertKept(session(), "owed-step:#12000", **dict(world, search=(0, "false 2\n12000\n11371")))

    def test_the_cards_of_a_released_session_are_every_card_it_read(self):
        world = {"search": (0, "false 3\n11371\n11372\n11373"), "jsons": {"11372": JSON_HELD, "11373": {"state": "closed"}},
                 "briefs": {"11372": own_wait("11372")}, "comments": {"11372": [CLAIM, CHECK]}}
        s = session()
        self.assertEqual(decide(s, APPLY, **world), [])
        self.assertEqual(sorted(s["held_cards"]), ["11371", "11372"])

    def test_check_by_unknown_is_never_soft(self):
        self.assertFalse("check-by-unknown".startswith(reaper.DONE_RELEASE_SOFT))
        for k in ("card-unknown:#1", "held-unknown:#1", "open-pr-unknown:x", "issue-unknown:#1", "claim-unknown",
                  "unchecked:x", "open-pr:r#1", "owed-step:#1", "waiting", "named-none", "named-unread:#1"):
            self.assertFalse(k.startswith(reaper.DONE_RELEASE_SOFT), k)


class OpenHeldCards(unittest.TestCase):
    """F3: an open held card ends only on proof that the wait is this session's own (#12383)."""

    def assertKept(self, why=("check-by-open",), **world):
        for mode in ("shadow", "apply"):
            t = session()
            keep = decide(t, dict(LIVE, DONE_RELEASE=mode), **world)
            self.assertIn("check-by-open", keep, mode)
            self.assertFalse(candidate(t), mode)
            self.assertEqual(t["done_release_held"], list(why), mode)

    def test_an_open_card_whose_oracle_step_is_an_agent_step_it_owes(self):
        # Q2: an OPEN card claim_class() calls owed is named as the owed step it is
        self.assertKept(("check-by-open", "owed-step:#11371"), briefs={"11371": owed("11371")})

    def test_an_open_card_with_an_overdue_check(self):
        self.assertKept(("check-by-open", "owed-step:#11371"), held=JSON_HELD_DUE)

    def test_a_wait_line_that_is_not_the_oracles_own(self):
        self.assertKept(briefs={"11371": BRIEF_LOOSE})

    def test_a_check_by_the_brief_does_not_name_or_one_posted_before_its_claim(self):
        self.assertKept(held=dict(JSON_HELD, pending_check_by="2027-02-02T08:00:00Z"))
        self.assertKept(comments={"11371": [dict(CHECK, createdAt="2027-01-13T00:00:00Z"), CLAIM]})

    def test_a_never_close_name_is_not_proven(self):
        s = session(tmux="uiux-1", name="uiux-1")
        decide(s, dict(LIVE, NEVER_CLOSE="uiux*"))
        self.assertFalse(candidate(s))


class Grace(unittest.TestCase):
    def test_a_session_idle_under_the_grace_is_kept_and_no_candidate(self):
        s = session(idle_min=20.0, text_at=NOW - 20 * 60)
        keep = decide(s, APPLY)
        self.assertTrue(keep)
        self.assertNotIn("done_release_close", s)

    def test_the_grace_replaces_the_idle_wait_between_thirty_and_sixty_minutes(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        keep = decide(s, APPLY)
        self.assertEqual(keep, [])
        self.assertEqual(s["done_release_close"]["overrode"], ["idle:45<60min"])
        self.assertEqual(list(s["done_release_close"]["cards"]), ["11371"])

    def test_the_grace_is_the_conf_value(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        self.assertTrue(decide(s, dict(APPLY, DONE_RELEASE_MINUTES="50")))
        s = session(idle_min=30.0, text_at=NOW - 30 * 60)
        self.assertEqual(decide(s, APPLY), [])


class Kept(unittest.TestCase):
    """Unsaved or running work, a question, an open card: the session stays whatever the mode."""

    def assertKept(self, s, expect, **world):
        for mode in ("shadow", "apply"):
            t = dict(s)
            keep = decide(t, dict(LIVE, DONE_RELEASE=mode), **world)
            self.assertIn(expect, " ".join(keep + (t.get("done_release_held") or [])), f"{mode}: {keep}")
            self.assertFalse(candidate(t), mode)

    def test_unpushed_or_uncommitted_work(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()], tmux="sprint-devflow")
        self.assertKept(s, "unpushed:", worktree=["unpushed:claude-11371-x"])
        self.assertKept(s, "uncommitted:", worktree=["uncommitted:claude-11371-x", "unpushed:claude-11371-x"])

    def test_unsaved_work_in_a_cwd_it_does_not_own_as_a_worktree(self):
        for state in (["uncommitted:x"], ["unpushed:x"], ["unchecked:x"]):
            with self.subTest(state=state):
                self.assertKept(session(cwd="/w/x"), state[0], cwd=state)
                self.assertKept(session(cwd="/w/x", owned=[wt("claude-9-x", "claude/9-x")]), state[0], cwd=state)

    def test_a_cwd_that_is_an_owned_worktree_is_read_once_as_one(self):
        w = wt()
        s = session(cwd=str(w["path"]), owned=[w])
        self.assertEqual(decide(s, APPLY, cwd=["uncommitted:x"]), [])

    def test_a_question_on_the_pane(self):
        text = "Please confirm.\n\n" + DONE
        self.assertKept(session(asking=True, last_text=text), "waiting")
        self.assertKept(session(asking=True), "waiting")
        self.assertKept(session(screen_tail="Do you want to proceed?\n 1. Yes"), "handoff-pending:prompt")

    def test_a_question_to_a_person_in_the_reply(self):
        for text in ("Leo，要 A 還是 B？請確認後我再 merge。", "I need your approval to close this later, nothing else open.",
                     "Please approve the deploy?"):
            with self.subTest(text=text):
                self.assertKept(session(tmux="sub-cost-1129", name="sub-cost-1129", last_text=text + "\n\n" + DONE),
                                "waiting")

    def test_a_waiting_keep_always_keeps(self):
        # N1: decide() gives `waiting` only for a pane question or a keyword outside the SESSION-DONE lines, so it is
        # never soft; a keyword inside the SESSION-DONE line gives no `waiting` keep at all
        self.assertFalse("waiting".startswith(reaper.DONE_RELEASE_SOFT))
        for text in ("Awaiting approval.\n\n" + DONE, "Please approve the deploy?\n\n" + DONE, "請確認\nSESSION-DONE: x"):
            with self.subTest(text=text):
                self.assertKept(session(last_text=text), "waiting")
                self.assertKept(session(last_text=text, idle_min=45.0, text_at=NOW - 45 * 60), "waiting")
        for text in ("All shipped.\n\nSESSION-DONE: the approval is Leo's", "x\n\nSESSION-DONE: 等你 later"):
            with self.subTest(text=text):
                s = session(last_text=text)
                self.assertEqual(decide(s, APPLY), [])
                self.assertEqual(s["done_release_close"]["overrode"], ["check-by-open"])

    def test_a_waiting_keyword_reply_that_names_an_open_or_unknown_pull_request(self):
        text = "The follow-up for #7981 is 待 merge and needs your approval.\n\nSESSION-DONE: handed over"
        s = session(claims=[(REPO, "7981")], owned=[wt("claude-7981-x", "claude/7981-x")], last_text=text)
        world = {"search": (0, "false 0"), "issues": {"7981": "CLOSED"}}
        origin = {ORIGIN: (0, "git@github.com:theQuert/stima-api.git\n")}
        # on its own branch, open or unknown
        self.assertKept(s, "open-pr:theQuert/stima-api#12999", gh={**origin, PR_HEAD: (0, "12999\n")}, **world)
        self.assertKept(s, "open-pr-unknown:claude/7981-x", gh={**origin, PR_HEAD: (1, "")}, **world)
        # on another branch, found by the search on the named number, or that search failed
        self.assertKept(s, "open-pr:theQuert/stima-api#12999",
                        gh={**origin, PR_HEAD: (0, ""), PR_SEARCH: (0, "12999\n")}, **world)
        self.assertKept(s, "open-pr-unknown:#7981", gh={**origin, PR_HEAD: (0, ""), PR_SEARCH: (1, "")}, **world)
        s = session(claims=[(REPO, "7981")], owned=[], last_text=text)
        self.assertKept(s, "open-pr:theQuert/stima-api#12999", gh={PR_SEARCH: (0, "12999\n")}, **world)

    def test_a_waiting_keyword_reply_naming_no_number_or_one_not_closed(self):
        # N3: `待 merge` naming no number may mean a pull request on a branch it no longer owns (#12999 here), which no
        # read of its own branches can see: it keeps, and nothing searches for it
        gh = {ORIGIN: (0, "git@github.com:theQuert/stima-api.git\n"), PR_HEAD: (0, ""), PR_SEARCH: (0, "12999\n")}
        own = {"claims": [(REPO, "7981")], "owned": [wt("claude-7981-x", "claude/7981-x")]}
        no_number = "Leo's approval is recorded; the follow-up fix is 待 merge.\n\nSESSION-DONE: handed over"
        for idle in (45.0, 836.0):
            with self.subTest(idle=idle):
                self.assertKept(session(last_text=no_number, idle_min=idle, text_at=NOW - idle * 60, **own), "named-none",
                                search=(0, "false 0"), gh=gh, issues={"7981": "CLOSED"})
        named = "The follow-up #12990 is 待 merge and needs your approval.\n\nSESSION-DONE: handed over"
        for issues, why in (({}, "named-unread:#12990"), ({"12990": "OPEN"}, "named-open:#12990"),
                            ({"12990": "UNKNOWN"}, "named-unknown:#12990")):
            with self.subTest(issues=issues):
                self.assertKept(session(last_text=named, **own), why, search=(0, "false 0"), gh=gh, card="CLOSED",
                                issues=issues)
        # a number this run did not read is never read now: the release makes no issue read of its own
        s = session(last_text=named, **own)
        with World(search=(0, "false 0"), gh=gh) as w, \
             mock.patch.object(reaper, "issue_state", side_effect=AssertionError("an issue read")), \
             mock.patch.object(reaper, "claim_card_state", return_value="closed"):
            reaper.decide(s, APPLY, NOW)
        self.assertEqual(s["done_release_held"], ["named-unread:#12990"])
        self.assertFalse([c for c in w.calls if c[:3] == ["gh", "pr", "list"]])

    def test_a_running_shell_a_loop_a_scheduled_task_a_subagent_or_an_unread_transcript(self):
        for kw, why in (({"bg_shells": [901]}, "shell-child"), ({"loop": True}, "loop-pending"),
                        ({"crons": 1}, "scheduled-task"), ({"scheduled": True}, "scheduled-task"),
                        ({"sub_active": 1}, "subagent-active"), ({"scan_unread": True}, "transcript-unread"),
                        ({"status": "busy"}, "status:busy"), ({"never_kill": [70987]}, "never-kill:"),
                        ({"fg": False}, "not-foreground")):
            with self.subTest(why=why):
                self.assertKept(session(**kw), why)

    def test_an_open_or_unreadable_claimed_card(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()])
        self.assertKept(s, "card-open:#7981", card="OPEN")
        self.assertKept(s, "card-unknown:#7981", card="UNKNOWN")

    def test_a_card_open_or_unknown_below_the_idle_threshold_is_read_here_too(self):
        for card, why in (("OPEN", "card-open:#7981"), ("UNKNOWN", "card-unknown:#7981")):
            with self.subTest(card=card):
                s = session(claims=[(REPO, "7981")], owned=[wt()], idle_min=45.0, text_at=NOW - 45 * 60)
                self.assertKept(s, why, card=card)

    def test_a_held_card_whose_step_is_owed_or_unknown(self):
        self.assertKept(session(), "held-unknown:#11371", held=JSON_HELD_CLEAR)

    def test_a_clear_held_card_keeps_the_judgement_decide_gives_it_at_every_idle_time(self):
        # R1: a person's reported stop on a CLEAR held card is `held-unknown:#12000` to decide() past IDLE_MINUTES
        # under ORACLE_NOT_MINE=shadow; the release keeps it at 45 minutes too, in both modes
        world = {"search": (0, "false 1\n12000"), "jsons": {"12000": JSON_HELD_CLEAR}, "briefs": {"12000": STOP}}
        for idle in (45.0, 836.0):
            with self.subTest(idle=idle):
                self.assertKept(session(idle_min=idle, text_at=NOW - idle * 60), "held-unknown:#12000", **world)
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        decide(s, APPLY, **world)
        self.assertEqual(s["done_release_held"], ["held-unknown:#12000"])
        # under a conf whose ORACLE_NOT_MINE is apply, decide() ends the stop past IDLE_MINUTES and so does the release
        cfg = dict(APPLY, ORACLE_NOT_MINE="apply")
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        self.assertEqual(decide(s, cfg, **world), [])
        self.assertIn("done_release_close", s)
        s = session()
        self.assertEqual(decide(s, cfg, **world), [])
        self.assertIn("12000", s["held_cards"])
        # and the release still ends one OPEN card proven its own wait on a check-by still ahead
        for idle in (45.0, 836.0):
            s = session(idle_min=idle, text_at=NOW - idle * 60)
            self.assertEqual(decide(s, APPLY), [], idle)
            self.assertNotIn("done_release_held", s)
            self.assertEqual(list(s["held_cards"]), ["11371"])

    def test_a_held_keep_found_only_by_the_release_itself(self):
        # under the idle threshold decide() reads no held card; the release reads them, and their keeps stand
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        self.assertKept(s, "owed-step:#12000", search=(0, "false 1\n12000"), jsons={"12000": JSON_HELD_CLEAR},
                        briefs={"12000": owed("12000")})

    def test_a_routed_session_and_a_blocked_one(self):
        s = session()
        cfg = dict(LIVE, DISPATCH_FILE="x", _routes={"11371": (s["tmux"], NOW - 60)})
        for mode in ("shadow", "apply"):
            t = dict(s)
            keep = decide(t, dict(cfg, DONE_RELEASE=mode))
            self.assertIn("routed:#11371", keep)
            self.assertNotIn("done_release_shadow", t)
        t = session(last_text="BLOCKED:#555 waits for a person\n\n" + DONE)
        decide(t, APPLY)
        self.assertNotIn("done_release_close", t)

    def test_a_never_close_name(self):
        for mode in ("shadow", "apply"):
            t = session(tmux="uiux-1", name="uiux-1")
            # Q3: the name is a keep of decide() itself, so no held card is read for it
            self.assertEqual(decide(t, dict(LIVE, DONE_RELEASE=mode, NEVER_CLOSE="uiux*")), ["never-close:uiux-1"])
            self.assertFalse(candidate(t))

    def test_a_failure_in_the_trial_keeps_the_session_and_says_so(self):
        s = session()
        with World(), mock.patch.object(reaper, "done_release_held", side_effect=RuntimeError("boom")):
            keep = reaper.decide(s, APPLY, NOW)
        self.assertEqual(keep, ["check-by-open"])
        self.assertIn("RuntimeError: boom", s["done_release_error"])
        self.assertNotIn("done_release_close", s)


class KeptReason(unittest.TestCase):
    """A done session that is no candidate says which gate kept it out, in the report row and in its done_held row."""

    def held(self, cfg=None, **kw):
        world = {k: kw.pop(k) for k in ("transcript", "held") if k in kw}
        s = session(**kw)
        decide(s, cfg, **world)
        return s.get("done_release_held")

    def test_each_cheap_gate_names_itself(self):
        self.assertEqual(self.held(idle_min=20.0, text_at=NOW - 20 * 60), ["grace:20<30min"])
        self.assertEqual(self.held(last_text="BLOCKED:#555 waits for a person\n\n" + DONE), ["blocked-in-reply"])
        self.assertEqual(self.held(transcript=False), ["no-transcript"])

    def test_a_hard_keep_a_held_name_and_a_busy_status_are_their_own_reason(self):
        for kw in ({"tmux": "infra", "name": "infra"}, {"last_text": "Awaiting approval.\n\n" + DONE}, {"status": "busy"}):
            with self.subTest(kw=kw):
                self.assertIsNone(self.held(**kw))

    def test_a_held_card_keep_is_the_reason(self):
        self.assertEqual(self.held(held=JSON_HELD_DUE), ["check-by-open", "owed-step:#11371"])

    def test_a_reply_that_is_not_done_a_candidate_and_off_record_no_reason(self):
        self.assertIsNone(self.held(last_text="Still working."))
        self.assertIsNone(self.held())
        self.assertIsNone(self.held(dict(LIVE, DONE_RELEASE="off"), idle_min=20.0, text_at=NOW - 20 * 60))

    def test_the_report_row_and_the_done_held_row_carry_it(self):
        s = session(idle_min=20.0, text_at=NOW - 3 * H)
        keep = decide(s)
        self.assertIn("done release kept: grace:20<30min", reaper.report_line(dict(s, descendants=0), keep, "keep"))
        with mock.patch.object(reaper, "run", side_effect=AssertionError("a GitHub read")):
            rows = reaper.done_held_rows([(s, keep, "keep")], dict(LIVE), NOW)
        self.assertEqual(rows[0]["release_kept"], ["grace:20<30min"])
        plain = session(text_at=NOW - 3 * H)
        with mock.patch.object(reaper, "run", side_effect=AssertionError("a GitHub read")):
            self.assertNotIn("release_kept", reaper.done_held_rows([(plain, ["check-by-open"], "keep")], dict(LIVE), NOW)[0])


class OnlySessionDone(unittest.TestCase):
    """F9: the release needs the `SESSION-DONE:` line itself; `SESSION-STATE: IDLE_NO_WORK` is not one."""

    def test_idle_no_work_is_no_candidate(self):
        for text in ("This session may be closed.\n\nSESSION-STATE: IDLE_NO_WORK", "nothing to do\n\nSESSION-STATE: IDLE_NO_WORK"):
            with self.subTest(text=text):
                s = session(last_text=text, idle_min=45.0, text_at=NOW - 45 * 60)
                self.assertTrue(reaper.said_done(s))  # the grace path's own reading still counts it
                self.assertTrue(decide(s, APPLY))
                self.assertFalse(candidate(s))


class Pinned(unittest.TestCase):
    """F8: three guarantees, each shown to fail under its mutant (the report names them)."""

    def test_a_keep_from_the_held_cards_the_release_reads_itself_keeps(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        keep = decide(s, APPLY, search=(0, "false 1\n12000"), jsons={"12000": JSON_HELD_CLEAR},
                      briefs={"12000": owed("12000")})
        self.assertEqual(keep, ["idle:45<60min"])
        self.assertEqual(s["done_release_held"], ["owed-step:#12000"])
        self.assertNotIn("done_release_close", s)

    def test_an_unknown_branch_card_keeps(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()], idle_min=45.0, text_at=NOW - 45 * 60)
        keep = decide(s, APPLY, card="UNKNOWN")
        self.assertEqual(keep, ["idle:45<60min"])
        self.assertEqual(s["done_release_held"], ["card-unknown:#7981"])
        self.assertNotIn("done_release_close", s)

    def test_never_close_is_in_the_gate(self):
        # no held card: since Q3 decide() keeps the name itself (`never-close:`), and the gate's own never_close()
        # still keeps it when handed only soft keeps
        for mode in ("shadow", "apply"):
            with self.subTest(mode=mode):
                cfg = dict(LIVE, DONE_RELEASE=mode)
                s = session(tmux="uiux-1", name="uiux-1", idle_min=45.0, text_at=NOW - 45 * 60)
                self.assertEqual(decide(s, dict(cfg, NEVER_CLOSE="uiux*"), search=(0, "false 0")),
                                 ["never-close:uiux-1", "idle:45<60min"])
                self.assertFalse(candidate(s))
                g = session(tmux="uiux-1", name="uiux-1", idle_min=45.0, text_at=NOW - 45 * 60)
                with World(search=(0, "false 0")):
                    self.assertEqual(reaper.done_release_keeps(g, dict(cfg, NEVER_CLOSE="uiux*"), ["idle:45<60min"], NOW),
                                     ["idle:45<60min"])
                self.assertFalse(candidate(g))
                t = session(tmux="uiux-1", name="uiux-1", idle_min=45.0, text_at=NOW - 45 * 60)
                decide(t, cfg, search=(0, "false 0"))
                self.assertTrue(candidate(t))  # the same session under an empty NEVER_CLOSE: only the name keeps it

    def test_a_held_card_with_a_due_check_beside_its_own_check_by_is_an_owed_step(self):
        # Q2: #11371's own check-by is still ahead (wait_bound() proves it), but a check is already due on it: the
        # session owes that result, so neither the not-mine path (#12383) nor the release ends the card
        world = {"jsons": {"11371": JSON_HELD_OWN_AND_DUE}}
        for idle in (45.0, 836.0):
            for mode in ("shadow", "apply"):
                with self.subTest(path="DONE_RELEASE", idle=idle, mode=mode):
                    s = session(idle_min=idle, text_at=NOW - idle * 60)
                    keep = decide(s, dict(LIVE, DONE_RELEASE=mode), **world)
                    self.assertTrue(keep)
                    self.assertFalse(candidate(s))
                    self.assertIn("owed-step:#11371", s["done_release_held"])
                with self.subTest(path="ORACLE_NOT_MINE", idle=idle, mode=mode):
                    s = session(idle_min=idle, text_at=NOW - idle * 60)
                    keep = decide(s, dict(LIVE, DONE_RELEASE="off", ORACLE_NOT_MINE=mode), **world)
                    self.assertTrue(keep)
                    self.assertNotIn("oracle_not_mine_shadow", s)
                    self.assertFalse(s.get("held_cards"))
                    if idle > 60 and mode == "apply":
                        self.assertIn("owed-step:#11371", keep)
        # the claim_class() judgement itself, which a branch claim's not-mine wait also goes through
        apply = dict(LIVE, ORACLE_NOT_MINE="apply")
        with World(**world):
            self.assertEqual(reaper.claim_class(own_wait(), REPO, "11371", session(), NOW, [], apply), ("owed", True))
        # a card with only its own check-by ahead still ends, on both paths
        with World():
            self.assertEqual(reaper.claim_class(own_wait(), REPO, "11371", session(), NOW, [], apply)[0], "ended")
        for idle in (45.0, 836.0):
            s = session(idle_min=idle, text_at=NOW - idle * 60)
            self.assertEqual(decide(s, APPLY), [], idle)
            s = session()
            self.assertEqual(decide(s, dict(LIVE, DONE_RELEASE="off", ORACLE_NOT_MINE="apply")), [])
            self.assertEqual(list(s["held_cards"]), ["11371"])

    def test_the_n2_left_guard_fixture_now_keeps_on_the_owed_step_and_reads_no_further(self):
        # the N2 fixture (#11371 with a due check, #12000 after it): since Q2 the due check keeps #11371 itself, and
        # #12000 is still never read
        world = {"search": (0, "false 2\n11371\n12000"),
                 "jsons": {"11371": JSON_HELD_OWN_AND_DUE, "12000": JSON_HELD_CLEAR}, "briefs": {"12000": owed("12000")}}
        for idle in (45.0, 836.0):
            for mode in ("shadow", "apply"):
                with self.subTest(idle=idle, mode=mode):
                    s = session(idle_min=idle, text_at=NOW - idle * 60)
                    with World(**world) as w:
                        keep = reaper.decide(s, dict(LIVE, DONE_RELEASE=mode), NOW)
                    self.assertTrue(keep)
                    self.assertFalse(candidate(s))
                    self.assertIn("owed-step:#11371", s["done_release_held"])
                    self.assertNotIn("12000", w.oracle_reads)

    def test_an_unread_held_read_keeps_even_when_held_gate_returns_no_keep(self):
        # F2: the release checks the read itself, not only held_gate()'s summary of it (an UNKNOWN in the read is
        # always a held_gate() keep, check-by-open or check-by-unknown, so there is no separate check for it)
        for held, why in (((["OPEN"], {"11371": "OPEN"}, [None], ["12000"]), "held-unread:#12000"),
                          ((["OPEN"], {"11371": "OPEN"}, [(["11371", "12000"], 1, [SID])], []), "held-unread:resume")):
            with self.subTest(why=why):
                s = session(idle_min=45.0, text_at=NOW - 45 * 60, _held=held)
                with mock.patch.object(reaper, "held_gate", return_value=[]):
                    self.assertTrue(decide(s, APPLY))
                self.assertEqual(s["done_release_held"], [why])
                self.assertFalse(candidate(s))


class Questions(unittest.TestCase):
    """Q1: a done reply that asks a person something contradicts itself, and keeps (`question:`), in both modes and at
    every idle time. A line in a code fence or the SESSION-DONE line itself is no question."""

    def assertQuestion(self, text, why):
        for idle in (45.0, 836.0):
            for mode in ("shadow", "apply"):
                with self.subTest(text=text, idle=idle, mode=mode):
                    s = session(last_text=text, idle_min=idle, text_at=NOW - idle * 60)
                    self.assertTrue(decide(s, dict(LIVE, DONE_RELEASE=mode)))
                    self.assertFalse(candidate(s))
                    self.assertEqual(s["done_release_held"], [why])

    def assertCandidate(self, text):
        for idle in (45.0, 836.0):
            with self.subTest(text=text, idle=idle):
                s = session(last_text=text, idle_min=idle, text_at=NOW - idle * 60)
                self.assertEqual(decide(s, APPLY), [])
                self.assertNotIn("done_release_held", s)

    def test_a_question_line_beside_the_done_line_keeps(self):
        self.assertQuestion("Merge it now?\n\nSESSION-DONE: approval asked", "question:Merge it now?")
        self.assertQuestion("要合併嗎？\n\nSESSION-DONE: approval asked", "question:要合併嗎？")
        self.assertQuestion("**Ship it on Monday?**  \n\n" + DONE, "question:**Ship it on Monday?**")
        self.assertQuestion("Which one (`A` or `B?`)\n\n" + DONE, "question:Which one (`A` or `B?`)")
        self.assertQuestion("「要合併嗎？」\n\n" + DONE, "question:「要合併嗎？」")

    def test_the_keep_is_forty_characters_without_control_characters(self):
        self.assertQuestion("\x1b[1m" + "a" * 50 + "?\n\n" + DONE, "question:[1m" + "a" * 37)

    def test_a_question_in_a_code_fence_or_the_done_line_does_not_keep(self):
        self.assertCandidate("Ran:\n```\nwhy is it red?\n```\nAll green now.\n\n" + DONE)
        self.assertCandidate("~~~\nok?\n~~~\n\n" + DONE)
        self.assertCandidate("All shipped.\n\nSESSION-DONE: who wakes it? its check-by")

    def test_a_reply_with_no_question_is_unchanged(self):
        self.assertCandidate("Everything is merged.\n\n" + DONE)
        self.assertCandidate("Is it merged? Yes, all of it.\n\n" + DONE)

    def test_a_question_costs_no_read(self):
        with World() as w:
            s = session(last_text="Merge it now?\n\n" + DONE, idle_min=45.0, text_at=NOW - 45 * 60)
            reaper.decide(s, dict(APPLY, DONE_GRACE="off"), NOW)
        self.assertEqual((w.searches, w.oracle_reads), ([], []))


class Cost(unittest.TestCase):
    """F11: off does no DONE_RELEASE work; shadow and apply reuse the sweep's held search. DONE_GRACE is off here: its
    own trial (a copy of the session) makes its own search, which is not this path's cost."""

    CFG = dict(LIVE, DONE_GRACE="off")

    def test_off_reads_nothing_for_the_release(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)  # decide() itself reads no held card under the threshold
        with World() as w:
            reaper.decide(s, dict(self.CFG, DONE_RELEASE="off"), NOW)
        self.assertEqual((w.searches, w.oracle_reads), ([], []))
        with World() as w:
            reaper.decide(session(idle_min=45.0, text_at=NOW - 45 * 60), self.CFG, NOW)
        self.assertEqual(len(w.searches), 1)  # shadow: the one search decide() did not make

    def test_shadow_reuses_the_search_decide_made(self):
        with World() as w:
            s = session()
            reaper.decide(s, self.CFG, NOW)
        self.assertIn("done_release_shadow", s)
        self.assertEqual(len(w.searches), 1)
        with World() as w:
            s = session(idle_min=45.0, text_at=NOW - 45 * 60)
            reaper.decide(s, dict(self.CFG, DONE_RELEASE="apply"), NOW)
            reaper.decide(s, dict(self.CFG, DONE_RELEASE="apply"), NOW)  # a second decide (confirm_close()) searches no more
        self.assertEqual(len(w.searches), 1)

    def test_a_session_a_cheap_gate_keeps_costs_no_read(self):
        for kw in ({"bg_shells": [1]}, {"asking": True}, {"last_text": "Please approve the merge?\n\n" + DONE}, {"tmux": "infra"}):
            with self.subTest(kw=kw), World() as w:
                reaper.decide(session(idle_min=45.0, text_at=NOW - 45 * 60, **kw), self.CFG, NOW)
                self.assertEqual(w.searches, [])

    def test_done_held_rows_make_no_github_read(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()], text_at=NOW - 3 * H)
        with mock.patch.dict(reaper._issue_cache, {}, clear=True), \
             mock.patch.dict(reaper._comments_cache, {}, clear=True), \
             mock.patch.object(reaper, "run", side_effect=AssertionError("a GitHub read")):
            rows = reaper.done_held_rows([(s, ["check-by-open"], "keep")], LIVE, NOW)
        self.assertEqual(rows[0]["keeps"], ["check-by-open", "card-unknown:#7981"])
        self.assertIsNone(rows[0]["excused"])


class NameFloor(unittest.TestCase):
    """#12289: AnyFast, infra, anyfast-pricing and relay-sop-N are never closed by any path, empty NEVER_CLOSE included."""

    FLOOR = ("infra", "AnyFast", "anyfast-pricing", "relay-sop-11230", "INFRA", "Relay-SOP-9")

    def every_path(self, **kw):
        return dict(LIVE, **{"DONE_RELEASE": "apply", "DONE_GRACE": "apply", "STATE_DONE": "apply",
                             "ORACLE_NOT_MINE": "apply", "NEVER_CLOSE": "", "PROTECT": "", **kw})

    def test_decide_keeps_a_floor_name_on_every_close_path(self):
        for name in self.FLOOR:
            for field in ("tmux", "name"):
                with self.subTest(name=name, field=field):
                    other = "work" if field == "tmux" else "other"
                    s = session(**{field: name, ("name" if field == "tmux" else "tmux"): other},
                                state={"state": "DONE", "claims": []})
                    keep = decide(s, self.every_path())
                    self.assertIn("protected", keep)
                    self.assertNotIn("done_release_close", s)
                    self.assertNotIn("state_close", s)
                    self.assertTrue(reaper.protected(self.every_path(), name))
                    self.assertTrue(reaper.never_close({"tmux": name}, self.every_path()))

    def test_the_idle_reap_keeps_one_with_nothing_else_against_it(self):
        s = session(tmux="infra", name="infra", claims=[(REPO, "7981")], owned=[wt()])
        with World(search=(0, "false 0"), card="CLOSED"):
            keep = reaper.decide(s, self.every_path(DONE_RELEASE="off", DONE_GRACE="off", STATE_DONE="off"), NOW)
        self.assertEqual(keep, ["protected", "never-close:infra"])
        s = session(tmux="infra-tools", name="infra-tools", claims=[(REPO, "7981")], owned=[wt()])
        with World(search=(0, "false 0"), card="CLOSED"):
            self.assertEqual(reaper.decide(s, self.every_path(DONE_RELEASE="off", DONE_GRACE="off", STATE_DONE="off"),
                                           NOW), [])

    def test_a_never_close_name_nothing_else_keeps_is_kept_on_every_path(self):
        # Q3 (review probe G): NEVER_CLOSE was read only by some close paths, so a NEVER_CLOSE name nothing else kept
        # was closed by the idle reap; decide() now keeps it as `never-close:<name>`, so no path closes it
        modes = {"shadow": dict(LIVE, DONE_RELEASE="shadow"),
                 "apply": self.every_path(), "off": self.every_path(DONE_RELEASE="off", DONE_GRACE="off",
                                                                     STATE_DONE="off", ORACLE_NOT_MINE="off")}
        for name, extra in (("uiux-1", {"NEVER_CLOSE": "uiux*"}), ("Homepage-2", {"NEVER_CLOSE": "uiux* homepage*"}),
                            ("infra", {}), ("relay-sop-11230", {})):
            for mode, cfg in modes.items():
                for field in ("tmux", "name"):
                    with self.subTest(name=name, mode=mode, field=field):
                        other = "work" if field == "tmux" else "other"
                        s = session(**{field: name, ("name" if field == "tmux" else "tmux"): other},
                                    state={"state": "DONE", "claims": []})
                        keep = decide(s, dict(cfg, **extra), search=(0, "false 0"))
                        self.assertIn(f"never-close:{name}", keep)
                        for k in ("done_release_close", "done_release_shadow", "state_close", "state_shadow",
                                  "oracle_not_mine_shadow"):
                            self.assertFalse(s.get(k), k)
                        self.assertFalse(s.get("done_grace_shadow"))
        # an ordinary name in the same state still closes on the idle path
        for mode, cfg in modes.items():
            with self.subTest(name="kaka-10669", mode=mode):
                s = session(state={"state": "DONE", "claims": []})
                self.assertEqual(decide(s, dict(cfg, NEVER_CLOSE="uiux*"), search=(0, "false 0")), [])
        # done_held still counts such a session as excused
        s = session(tmux="uiux-1", name="uiux-1", text_at=NOW - 3 * H)
        with mock.patch.dict(reaper._issue_cache, {}, clear=True):
            rows = reaper.done_held_rows([(s, ["never-close:uiux-1"], "keep")], dict(LIVE, NEVER_CLOSE="uiux*"), NOW)
        self.assertIs(rows[0]["excused"], True)

    def test_infra_is_an_exact_name_and_the_others_are_prefixes(self):
        cfg = self.every_path()
        for name in ("infra-tools", "infrastructure", "my-infra", "anyfas", "relay-sop", "relay-sops-1"):
            with self.subTest(name=name):
                self.assertFalse(reaper.protected(cfg, name))
                self.assertFalse(reaper.never_close({"tmux": name}, cfg))
        s = session(tmux="infra-tools", name="infra-tools")
        self.assertEqual(decide(s, dict(cfg, ORACLE_NOT_MINE="shadow")), [])
        self.assertIn("done_release_close", s)

    def test_a_conf_that_sets_protect_and_never_close_still_adds_to_the_floor(self):
        cfg = dict(self.every_path(), PROTECT="keep-*", NEVER_CLOSE="uiux*")
        for name in ("keep-me", "uiux-1", "infra", "anyfast-x"):
            self.assertTrue(reaper.protected(cfg, name) or reaper.never_close({"tmux": name}, cfg), name)

    def test_the_other_close_paths_never_pick_a_floor_name(self):
        # BARE_TMUX: a quiet bare shell session
        old = int(NOW - 9 * H)
        rows = "".join("\t".join(map(str, (n, f"${i}", 0, old, old, 100 + i, "zsh"))) + "\n"
                       for i, n in enumerate(("infra", "AnyFast", "relay-sop-11230", "infra-tools")))
        table = {100 + i: (1, "Sun Nov 22 00:00:00 2026", "-zsh") for i in range(4)}
        cfg = dict(reaper.DEFAULTS, NEVER_CLOSE="", PROTECT="", CC_NEVER_KILL_PIDS="")
        with mock.patch.object(reaper, "tmux", return_value=(0, rows)), \
             mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": ""}):
            self.assertEqual([x[0] for x in reaper.bare_tmux_sessions(cfg, NOW, table)], ["infra-tools"])
        # BG_STOP: a finished job whose name an allowlist (here `*`) would take
        start = "Sun Nov 22 00:00:00 2026"
        table = {7: (1, start, "claude --bg")}
        worker = {"pid": 7, "procStart": start, "sessionId": "a-sid"}
        cfg = dict(reaper.DEFAULTS, NEVER_CLOSE="", PROTECT="", BG_STOP_NAMES="*", CC_NEVER_KILL_PIDS="")
        for name in ("infra", "AnyFast pricing", "anyfast-pricing", "relay-sop-11230"):
            job = {"name": name, "state": "done", "inFlight": {"tasks": 0, "queued": 0}}
            self.assertEqual(reaper.bg_judge("a0000001", worker, job, table, set(), cfg, NOW), ("", "protected"), name)

    def test_a_no_agent_tmux_session_with_a_held_name_is_never_due(self):
        # P-1: release_dead_claims() releases the cards of a `due` no-agent session (NO_AGENT_RELEASE=apply live)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        cfg = dict(reaper.DEFAULTS, STATE_DIR=str(d), NO_AGENT_GRACE_HOURS="6", NEVER_CLOSE="uiux*", PROTECT="keep-*")
        names = ("infra", "anyfast", "anyfast-pricing", "relay-sop-11230", "uiux-1", "keep-me", "infra-tools", "skill-audit")
        live = {n: {"id": f"${i}", "agent": False, "activity": NOW - 7 * H} for i, n in enumerate(names)}
        reaper.no_agent_sessions(cfg, NOW, live)
        got = reaper.no_agent_sessions(cfg, NOW + 7 * H, live)
        self.assertEqual(sorted(got["due"]), ["infra-tools", "skill-audit"])
        self.assertEqual(got["young"], {})
        self.assertEqual(sorted(reaper.no_agent_sessions(dict(cfg, NO_AGENT_NEVER="skill-*"), NOW + 7 * H, live)["due"]),
                         ["infra-tools"])

    def test_reap_itself_refuses_a_floor_name(self):
        s = session(tmux="relay-sop-11230", name="relay-sop-11230", status_at=5, file="/nonexistent/f.json", start="x",
                    pane="%1")
        fresh = {"status": "idle", "statusUpdatedAt": 5}
        table = {11: (1, "x", "claude")}
        state = {"session": "relay-sop-11230", "session_id": "$1", "pane_pid": 1, "alone": True, "screen": ""}
        with mock.patch.object(reaper.Path, "read_text", return_value=json.dumps(fresh)), \
             mock.patch.object(reaper, "ps_table", return_value=table), \
             mock.patch.object(reaper, "foreground", return_value=True), \
             mock.patch.object(reaper, "pane_state", return_value=state), \
             mock.patch.object(reaper, "is_ancestor", return_value=True), \
             mock.patch.object(reaper, "tmux", side_effect=AssertionError("typed into a pane")):
            self.assertEqual(reaper.reap(s, dict(LIVE, PROTECT=""), NOW), ("skipped:protected", []))


class DoneHeld(unittest.TestCase):
    def rows(self, *entries, cfg=None, cards="CLOSED", read=True):
        """done_held_rows() on what the sweep read (`read`: every claimed card's state and comments are cached)."""
        refs = [(r, n) for s, _, _ in entries for r, n in s.get("claims") or ()]
        states = {(r, str(n)): cards for r, n in refs} if read else {}
        comments = {(r, n): [] for r, n in refs} if read else {}
        with mock.patch.dict(reaper._issue_cache, states, clear=True), \
             mock.patch.dict(reaper._comments_cache, comments, clear=True), \
             mock.patch.object(reaper, "run", side_effect=AssertionError("a GitHub read")):
            return reaper.done_held_rows(list(entries), cfg or dict(LIVE), NOW)

    def done(self, hours, **kw):
        return session(text_at=NOW - hours * H, idle_min=hours * 60, **kw)

    def test_a_row_is_tmux_short_sid_hours_keeps_and_excused(self):
        got = self.rows((self.done(3.0), ["check-by-open"], "keep"))
        self.assertEqual(got, [{"tmux": "kaka-10669", "sid": SID[:8], "hours": 3.0, "keeps": ["check-by-open"],
                                "excused": False}])

    def test_unsaved_or_running_work_excuses_the_row(self):
        for keep in (["uncommitted:wt"], ["unpushed:wt"], ["shell-child"], ["subagent-active"], ["loop-pending"],
                     ["scheduled-task"], ["status:busy"], ["check-by-unknown", "unpushed:wt", "waiting"]):
            with self.subTest(keep=keep):
                self.assertTrue(self.rows((self.done(3.0), keep, "keep"))[0]["excused"])
        for keep in (["check-by-open"], ["waiting"], ["claim-unknown"], ["check-by-unknown", "waiting-keyword"]):
            with self.subTest(keep=keep):
                self.assertIs(self.rows((self.done(3.0), keep, "keep"))[0]["excused"], False)

    def test_a_protected_or_never_close_name_is_listed_and_excused(self):
        cfg = dict(LIVE, PROTECT="keep-*", NEVER_CLOSE="uiux*")
        got = self.rows(*[(self.done(5.0, tmux=n, name=n), ["protected"], "keep") for n in ("infra", "keep-x", "uiux-1")],
                        cfg=cfg)
        self.assertEqual([(r["tmux"], r["excused"]) for r in got], [("infra", True), ("keep-x", True), ("uiux-1", True)])

    def test_a_card_that_cannot_be_read_lists_the_session_as_held_unknown(self):
        # F10: the row is there, `excused` null (a reader counts it as held) and its keeps name the card
        s = self.done(4.0, claims=[(REPO, "7981")], owned=[wt()])
        for kw in ({"cards": "UNKNOWN"}, {"read": False}):
            with self.subTest(kw=kw):
                got = self.rows((s, ["check-by-open"], "keep"), **kw)
                self.assertEqual(got, [{"tmux": "kaka-10669", "sid": SID[:8], "hours": 4.0,
                                        "keeps": ["check-by-open", "card-unknown:#7981"], "excused": None}])
        got = self.rows((s, ["card-unknown:#7981"], "keep"), cards="UNKNOWN")
        self.assertEqual(got[0]["keeps"], ["card-unknown:#7981"])
        got = self.rows((s, ["unpushed:x"], "keep"), cards="UNKNOWN")
        self.assertIs(got[0]["excused"], True)  # unsaved work excuses it, whatever the card

    def test_only_a_session_past_the_alert_hours_after_its_own_done_with_no_open_card_is_listed(self):
        young = self.done(1.0)
        not_done = session(last_text="working", text_at=NOW - 5 * H)
        reaped = self.done(4.0, tmux="gone")
        got = self.rows((young, ["x"], "keep"), (not_done, ["x"], "keep"), (reaped, [], "reaped, verified"))
        self.assertEqual(got, [])
        open_card = self.done(4.0, claims=[(REPO, "7981")], owned=[wt()])
        self.assertEqual(self.rows((open_card, ["card-open:#7981"], "keep"), cards="OPEN"), [])
        bg = self.done(4.0, kind="bg")
        self.assertEqual(self.rows((bg, ["kind:bg"], "keep")), [])


class Report(unittest.TestCase):
    def test_the_report_row_names_the_shadow_and_the_keeps_it_overrode(self):
        s = session()
        keep = decide(s)
        line = reaper.report_line(dict(s, claim_marks=[], descendants=0), keep, "would-close")
        self.assertIn("would-close: done release (shadow): overrode check-by-open; cards #11371", line)
        applied = session()
        decide(applied, APPLY)
        self.assertIn("done release (apply): overrode check-by-open",
                      reaper.report_line(dict(applied, descendants=0), [], "reaped, verified"))

    def test_the_close_paths_list_it_with_its_mode_candidates_and_acted(self):
        a, b = session(), session(tmux="b")
        decide(a)
        decide(b, APPLY)
        rows = reaper.path_rows(LIVE, True, [(a, ["check-by-open"], "would-close")], [], 0, [], 0)
        self.assertEqual(rows["DONE_RELEASE"], ("shadow", 1, 0))
        rows = reaper.path_rows(APPLY, True,
                                [(a, ["check-by-open"], "would-close"), (b, [], "reaped, verified")], [], 0, [], 0)
        self.assertEqual(rows["DONE_RELEASE"], ("apply", 1, 1))
        self.assertTrue(any(l.startswith("- DONE_RELEASE: shadow; candidates 1; acted 0 (reports only")
                            for l in reaper.path_lines(reaper.path_rows(LIVE, True, [(a, ["x"], "would-close")],
                                                                        [], 0, [], 0))))

    def test_the_close_log_names_the_rule_and_its_own_threshold(self):
        s = session(idle_min=45.0)
        decide(s, APPLY)
        info = reaper.close_info(s, APPLY, NOW)
        self.assertEqual((info["reason"], info["threshold"], info["said_done"]), ("done-release", 30, True))


class NotMineComment(unittest.TestCase):
    """The close comments on the held card as not mine, and releases nothing: the dispatcher resumes the session."""

    def test_the_held_card_gets_a_not_mine_comment_and_no_release(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        cfg = dict(APPLY, REAPED_DIR=str(d / "reaped"), CLOSED_LOG=str(d / "closed.md"))
        s = session(claims=[(REPO, "7981")], owned=[wt()])
        self.assertEqual(decide(s, cfg), [])
        claims, not_mine = reaper.close_claims(s, cfg)
        self.assertEqual(sorted(n for _, n in claims), ["11371", "7981"])
        with mock.patch.object(reaper, "oracle_json", return_value=JSON_HELD), \
             mock.patch.object(reaper, "oracle_brief", return_value=own_wait()), \
             mock.patch.object(reaper, "has_marker", return_value=False), \
             mock.patch.object(reaper, "issue_comments", return_value=[]), \
             mock.patch.object(reaper, "comment", return_value=True) as comment:
            ok = reaper.finish_close(s["tmux"], SID, s["cwd"], claims, "x", "%1", "$1", True, cfg, NOW, 4242, not_mine,
                                     close=reaper.close_info(s, cfg, NOW))
        self.assertTrue(ok)
        bodies = {c.args[0][1]: c.args[1] for c in comment.call_args_list}
        self.assertEqual(sorted(bodies), ["11371", "7981"])
        self.assertIn("The claim stays with it, not released", bodies["11371"])
        self.assertNotRegex(bodies["11371"].splitlines()[0], r"(?i)^[ \t*_]*(released|claimed) by\b")
        self.assertIn(f"session-reaper-notmine:{SID}:4242", bodies["11371"])
        self.assertRegex(bodies["7981"].splitlines()[0], r"^Released by")  # the closed branch card: as every done close


class Counter(unittest.TestCase):
    """DONE_RELEASE counts clean rounds like the other shadow paths; only a pull request promotes it (F4)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.conf = ("APPLY=1\nDONE_RELEASE=shadow\nSTATE_DONE=off\nORACLE_NOT_MINE=off\nDONE_GRACE=off\n"
                     "BARE_TMUX=off\nBG_STOP=off\n")
        self.live.write_text(self.conf)
        self.sdir = self.tmp / "state"
        self.sdir.mkdir()
        patcher = mock.patch.object(reaper, "CONFIG", self.live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, i, sids, status="idle", active=1):
        seen = []
        for sid in sids:
            s = {"sid": sid, "tmux": f"t-{sid}", "status": status, "idle_min": 90, "status_at": active,
                 "done_release_shadow": {"overrode": ["check-by-open"], "cards": {}}}
            seen.append((s, ["check-by-open"], "would-close"))
        return reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.sdir, NOW + i * 1800,
                                    False, {}, {})

    def counter(self):
        return json.loads(reaper.rounds_path(self.sdir, self.live).read_text())["DONE_RELEASE"]

    def test_it_is_a_shadow_source_promoted_by_a_pull_request_only(self):
        self.assertIn("DONE_RELEASE", reaper.SHADOW_SOURCES)
        self.assertIn("DONE_RELEASE", reaper.PR_ONLY_SOURCES)
        self.assertTrue(reaper._source_hit({"done_release_shadow": {"overrode": ["x"], "cards": {}}}, "DONE_RELEASE"))
        self.assertFalse(reaper._source_hit({}, "DONE_RELEASE"))

    def test_clean_rounds_are_counted_and_reported_and_the_conf_is_untouched(self):
        lines = []
        for i in range(8):
            lines += self.sweep(i, ("a", "b", "c"))
        self.assertEqual(self.live.read_text(), self.conf)
        self.assertEqual(self.counter()["streak"], 7)  # the first round has nothing to verify
        self.assertNotIn("flipped_at", self.counter())
        self.assertFalse(any("FLIP" in l for l in lines), lines)
        last = [l for l in lines if l.startswith("- DONE_RELEASE=shadow:")][-1]
        self.assertIn("7/5 clean rounds, 3 distinct sessions", last)
        self.assertTrue(last.endswith("; promoted by a pull request only"), last)

    def test_a_candidate_used_after_it_was_called_finished_resets_the_streak(self):
        for i in range(3):
            self.sweep(i, ("a", "b", "c"))
        self.sweep(3, ("a", "b", "c"), active=2)  # its activity moved: the dispatcher or a person resumed it
        self.assertEqual(self.counter()["streak"], 0)
        self.assertEqual(self.counter()["misses"][0]["was"], "idle 90m")

    def test_a_decide_error_in_the_path_counts_no_round(self):
        s = session(done_release_error="RuntimeError: boom")
        with mock.patch.object(reaper, "SKIPPED", []), mock.patch.object(reaper, "STATE_ROWS", []), \
                mock.patch.object(reaper, "ORACLE_SKIPPED", [0]):
            self.assertEqual(reaper.evaluation_gaps(True, True, [(session(), [], "keep")]), {})
            gaps = reaper.evaluation_gaps(True, True, [(s, ["x"], "keep")])
            self.assertEqual(list(gaps), ["DONE_RELEASE"])  # an error names only its own path
            # a sweep that aborted, had no state or left a session unjudged is a gap for it as for the others
            self.assertEqual(set(reaper.evaluation_gaps(False, True, [])),
                             {"STATE_DONE", "ORACLE_NOT_MINE", "DONE_GRACE", "DONE_RELEASE"})
            self.assertIn("DONE_RELEASE", reaper.evaluation_gaps(True, False, []))
            self.assertIn("DONE_RELEASE", reaper.evaluation_gaps(True, True, [(session(), ["unjudged:run-budget"], "keep")]))
            self.assertIn("DONE_RELEASE", reaper.evaluation_gaps(True, True, [(session(scan_unread=True), ["x"], "keep")]))


class Main(unittest.TestCase):
    """main() on a live config in a scratch HOME: the report, the Close paths row, sessions.json and the counter."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live_file = self.tmp / "live" / "sessions.json"
        self.live = self.tmp / "session-reaper.conf"
        self.base = (f"REPORT={self.tmp / 'report.md'}\nCC_NEVER_KILL_PIDS=\nDONE_INBOX=\n"
                     f"REAPED_DIR={self.tmp / 'reaped'}\nCLOSED_LOG={self.tmp / 'closed.md'}\n"
                     "DEAD_CLAIMS=off\nBARE_TMUX=off\nBG_STOP=off\nNEVER_CLOSE=\nPROTECT=\nSTATE_DONE=off\n"
                     "ORACLE_NOT_MINE=shadow\n"  # idle 180 min: the not-mine close would take the session first
                     f"DISPATCH_FILE=\nCHECKBY_REPO={REPO}\nAPPLY=1\n")

    def sessions(self):
        t = time.time() - 3 * H
        common = dict(last_text="All merged.\n\n" + DONE, text_at=t, prompt_at=t - 600, idle_min=180.0, fg=True,
                      file=str(self.tmp / "x.json"), start="A", pane="%1", status_at=1)
        return [session(tmux="kaka-10669", name="kaka-10669", sid=SID, **common),
                session(tmux="infra", name="infra", sid="2" * 8 + SID[8:], **common),
                session(tmux="work", name="work", sid="3" * 8 + SID[8:], **{**common, "bg_shells": [901]})]

    def run_main(self, conf, reap=None):
        self.live.write_text(self.base + conf)
        reap = reap or mock.Mock(side_effect=AssertionError("a test run never reaps"))
        self.searched = []

        def held(s, cfg, skip=(), at=None):  # the sid search: #11371, a card each session holds by comment
            self.searched.append(s["tmux"])
            s["held_found"], s["held_resume"], s["held_left"] = {"11371": "OPEN"}, None, []
            return ["OPEN"]
        patches = [mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "CONFIG", self.live),
                   mock.patch.object(reaper, "gather", return_value=self.sessions()),
                   mock.patch.object(reaper, "reap", reap),
                   mock.patch.object(reaper, "recover_exiting", return_value=[]),
                   mock.patch.object(reaper, "alert"), mock.patch.object(reaper, "oracle_claims", return_value=[]),
                   mock.patch.object(reaper, "held_checkbys", side_effect=held),
                   mock.patch.object(reaper, "oracle_brief", side_effect=lambda r, n, c, at: own_wait(n)),
                   mock.patch.object(reaper, "oracle_json", return_value=JSON_HELD),
                   mock.patch.object(reaper, "issue_comments", return_value=[CLAIM, CHECK]),
                   mock.patch.object(reaper, "transcript_path", return_value=Path("/x/t.jsonl")),
                   mock.patch.object(reaper, "worktree_state", return_value=[]),
                   mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "", ss.ENV_FILE: str(self.live_file)})]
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

    def test_shadow_reports_the_candidate_closes_nothing_and_lists_the_held_slot(self):
        rc, report = self.run_main("DONE_RELEASE=shadow\n")
        self.assertEqual(rc, 0)
        row = next(l for l in report.splitlines() if l.startswith("| kaka-10669 |"))
        self.assertIn("would-close: done release (shadow): overrode check-by-open; cards #11371", row)
        self.assertIn("- DONE_RELEASE: shadow; candidates 1; acted 0 (reports only, closes nothing)", report)
        self.assertNotIn("done release", next(l for l in report.splitlines() if l.startswith("| infra |")))
        self.assertNotIn("done release", next(l for l in report.splitlines() if l.startswith("| work |")))
        self.assertIn("- DONE_RELEASE=shadow: 0/5 clean rounds", report)
        self.assertIn("; promoted by a pull request only", next(l for l in report.splitlines()
                                                               if l.startswith("- DONE_RELEASE=shadow:")))
        self.assertEqual(self.searched.count("kaka-10669"), 1)  # decide()'s search is the release's too
        doc = json.loads(self.live_file.read_text())
        by = {r["tmux"]: r for r in doc["done_held"]}
        self.assertEqual(sorted(by), ["infra", "kaka-10669", "work"])
        self.assertEqual((by["kaka-10669"]["sid"], by["kaka-10669"]["excused"], by["kaka-10669"]["hours"]),
                         (SID[:8], False, 3.0))
        self.assertEqual(by["kaka-10669"]["keeps"], ["check-by-open"])
        self.assertTrue(by["infra"]["excused"])  # a floor name: never closed, so not a defect
        self.assertTrue(by["work"]["excused"])  # a running shell

    def test_apply_closes_the_candidate_only(self):
        reaped = []

        def reap(s, cfg, now):
            reaped.append(s["tmux"])
            return "reaped", []
        rc, report = self.run_main("DONE_RELEASE=apply\n", mock.Mock(side_effect=reap))
        self.assertEqual(reaped, ["kaka-10669"])
        row = next(l for l in report.splitlines() if l.startswith("| kaka-10669 |"))
        self.assertIn("done release (apply): overrode check-by-open", row)
        self.assertIn("- DONE_RELEASE: apply; candidates 0; acted 1", report)
        self.assertNotIn("DONE_RELEASE=shadow:", report)

    def test_off_changes_nothing_for_the_session_and_still_lists_the_held_slots(self):
        rc, report = self.run_main("DONE_RELEASE=off\n")
        self.assertNotIn("done release", report)
        self.assertIn("- DONE_RELEASE: off; candidates 0; acted 0", report)
        doc = json.loads(self.live_file.read_text())
        self.assertEqual(sorted(r["tmux"] for r in doc["done_held"]), ["infra", "kaka-10669", "work"])


if __name__ == "__main__":
    unittest.main()
