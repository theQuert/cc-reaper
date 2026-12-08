#!/usr/bin/env python3
"""stima-api#12453: sessions past their own SESSION-DONE held 20-slot host capacity for hours.

A session that ended its last reply on `SESSION-DONE:`, holds no open claim and has no unsaved or running work was kept
by `waiting` (the keyword on its own done reply), `check-by-open` or `check-by-unknown`, so every close path had no
candidate and only the `done-alive` alert printed. DONE_RELEASE (off | shadow | apply, default shadow) closes it after
DONE_RELEASE_MINUTES idle: the held card is commented not-mine, never released, so the dispatcher resumes the session at
its check-by. The name floor (`anyfast*`, `infra`, `relay-sop-*`) is closed to every path, whatever NEVER_CLOSE says.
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
NOW = 1_800_000_000.0
H = 3600
# the live conf of 2026-12-08: NEVER_CLOSE empty, every other path in shadow
LIVE = dict(reaper.DEFAULTS, IDLE_MINUTES="60", CHECKBY_REPO=REPO, DISPATCH_FILE="", NEVER_CLOSE="", PROTECT="",
            DONE_GRACE="shadow", STATE_DONE="shadow", ORACLE_NOT_MINE="shadow")
DONE = "SESSION-DONE: #11371 shipped; its check-by wakes a session"
JSON_HELD = {"state": "open", "claimant": {"session": SID, "name": "kaka-10669", "harness": "claude"},
             "pending_check_by": "2027-02-01T08:00:00Z", "due_check": ""}
JSON_HELD_CLEAR = dict(JSON_HELD, pending_check_by="")
BRIEF_HELD = ("delivery #11371: serving-verified -> wait check-by  [d]\n"
              "  check-by scheduled for 2027-02-01T08:00:00Z; the stranded-step dispatcher wakes the session then.")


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
    """decide() with GitHub and the filesystem answered from here: the sid search (`run`), the held card's oracle
    reads, every claimed card's state, the worktree checks and the transcript."""

    def __init__(self, search=(0, "false 1\n11371"), held=JSON_HELD, card="CLOSED", worktree=(), transcript=True):
        self.search, self.held, self.card, self.worktree, self.transcript = search, held, card, list(worktree), transcript
        self.searches = []

    def run(self, cmd, timeout=30, cwd=None):
        if cmd[:5] == ["gh", "api", "-X", "GET", "search/issues"]:
            self.searches.append(cmd)
            return self.search
        return 1, ""

    def __enter__(self):
        brief = lambda r, n, c, at: BRIEF_HELD if str(n) == "11371" else None  # noqa: E731
        self.patches = [
            mock.patch.object(reaper, "run", side_effect=self.run),
            mock.patch.object(reaper, "indexed_checkbys", return_value=set()),
            mock.patch.object(reaper, "oracle_json", side_effect=lambda r, n, c: self.held if str(n) == "11371" else None),
            mock.patch.object(reaper, "oracle_brief", side_effect=brief),
            mock.patch.object(reaper, "checkby_state", return_value="CLEAR"),
            mock.patch.object(reaper, "issue_state", return_value=self.card),
            mock.patch.object(reaper, "issue_comments", return_value=[]),
            mock.patch.object(reaper, "worktree_state", side_effect=lambda w, c: list(self.worktree)),
            mock.patch.object(reaper, "transcript_path", return_value=Path("/x/t.jsonl") if self.transcript else None),
            mock.patch.object(reaper, "refresh_briefs", return_value=[])]
        for p in self.patches:
            p.start()
        reaper._claim_cache.clear()
        reaper._comments_cache.clear()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def decide(s, cfg=None, **world):
    with World(**world):
        return reaper.decide(s, cfg or dict(LIVE, DONE_RELEASE="shadow"), NOW)


class Candidates(unittest.TestCase):
    """The three keeps of the audit's cases, and what each mode does with them."""

    def test_a_done_reply_that_matches_the_waiting_keyword_is_a_candidate(self):
        text = "I need your approval to close this later, nothing else open.\n\n" + DONE
        s = session(tmux="sub-cost-1129", name="sub-cost-1129", last_text=text, idle_min=925.0)
        keep = decide(s, search=(0, "false 0"))
        self.assertEqual(keep, ["waiting"])  # shadow: kept, and says what it would do
        self.assertEqual(s["done_release_shadow"]["overrode"], ["waiting"])
        self.assertEqual(s["done_release_shadow"]["cards"], {})
        keep = decide(session(last_text=text), dict(LIVE, DONE_RELEASE="apply"), search=(0, "false 0"))
        self.assertEqual(keep, [])

    def test_a_done_session_with_an_open_check_by_on_a_held_card_is_a_candidate(self):
        s = session()
        keep = decide(s)
        self.assertEqual(keep, ["check-by-open"])
        self.assertEqual(s["done_release_shadow"]["overrode"], ["check-by-open"])
        self.assertEqual(list(s["done_release_shadow"]["cards"]), ["11371"])
        self.assertNotIn("done_release_close", s)

    def test_a_done_session_whose_check_by_cannot_be_read_is_a_candidate(self):
        s = session(tmux="seo-geo-1206", name="stima-api-13", idle_min=304.0)
        keep = decide(s, search=(1, ""))
        self.assertEqual(keep, ["check-by-unknown"])
        self.assertEqual(s["done_release_shadow"]["overrode"], ["check-by-unknown"])
        self.assertEqual(s["done_release_shadow"]["cards"], {})

    def test_apply_clears_the_keeps_and_names_the_held_card_for_a_not_mine_comment(self):
        s = session()
        self.assertEqual(decide(s, dict(LIVE, DONE_RELEASE="apply")), [])
        self.assertEqual(s["done_release_close"]["overrode"], ["check-by-open"])
        claims, not_mine = reaper.close_claims(s, LIVE)
        self.assertEqual(claims, [(REPO, "11371")])
        self.assertEqual(list(not_mine), ["11371"])
        self.assertNotIn("done_release_shadow", s)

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
        with World(card="OPEN"), mock.patch.object(reaper, "issue_comments", return_value=released):
            keep = reaper.decide(s, dict(LIVE, DONE_RELEASE="apply"), NOW)
        self.assertEqual(keep, [])

    def test_the_default_mode_is_shadow_and_the_grace_is_thirty_minutes(self):
        self.assertEqual(reaper.DEFAULTS["DONE_RELEASE"], "shadow")
        self.assertEqual(reaper.DEFAULTS["DONE_RELEASE_MINUTES"], "30")
        cfg = {k: v for k, v in LIVE.items() if k not in ("DONE_RELEASE", "DONE_RELEASE_MINUTES")}
        s = session()
        cfg = dict(reaper.DEFAULTS, **{k: v for k, v in cfg.items() if k not in reaper.DEFAULTS or v != reaper.DEFAULTS[k]})
        self.assertEqual(decide(s, cfg), ["check-by-open"])
        self.assertIn("done_release_shadow", s)

    def test_off_marks_nothing(self):
        s = session()
        self.assertEqual(decide(s, dict(LIVE, DONE_RELEASE="off")), ["check-by-open"])
        self.assertNotIn("done_release_shadow", s)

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


class Grace(unittest.TestCase):
    def test_a_session_idle_under_the_grace_is_kept_and_no_candidate(self):
        s = session(idle_min=20.0, text_at=NOW - 20 * 60)
        keep = decide(s, dict(LIVE, DONE_RELEASE="apply"))
        self.assertTrue(keep)
        self.assertNotIn("done_release_close", s)

    def test_the_grace_replaces_the_idle_wait_between_thirty_and_sixty_minutes(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        keep = decide(s, dict(LIVE, DONE_RELEASE="apply"))
        self.assertEqual(keep, [])
        self.assertEqual(s["done_release_close"]["overrode"], ["idle:45<60min", "check-by-open"])

    def test_the_grace_is_the_conf_value(self):
        s = session(idle_min=45.0, text_at=NOW - 45 * 60)
        self.assertTrue(decide(s, dict(LIVE, DONE_RELEASE="apply", DONE_RELEASE_MINUTES="50")))
        s = session(idle_min=30.0, text_at=NOW - 30 * 60)
        self.assertEqual(decide(s, dict(LIVE, DONE_RELEASE="apply")), [])


class Kept(unittest.TestCase):
    """Unsaved or running work, a pane question, an open card: the session stays whatever the mode."""

    def assertKept(self, s, expect, **world):
        for mode in ("shadow", "apply"):
            t = dict(s)
            keep = decide(t, dict(LIVE, DONE_RELEASE=mode), **world)
            self.assertIn(expect, " ".join(keep), f"{mode}: {keep}")
            self.assertNotIn("done_release_shadow", t)
            self.assertNotIn("done_release_close", t)

    def test_unpushed_or_uncommitted_work(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()], tmux="sprint-devflow")
        self.assertKept(s, "unpushed:", worktree=["unpushed:claude-11371-x"])
        self.assertKept(s, "uncommitted:", worktree=["uncommitted:claude-11371-x", "unpushed:claude-11371-x"])

    def test_a_question_on_the_pane(self):
        text = "Please confirm.\n\n" + DONE
        self.assertKept(session(asking=True, last_text=text), "waiting")
        self.assertKept(session(asking=True), "waiting")
        self.assertKept(session(screen_tail="Do you want to proceed?\n 1. Yes"), "handoff-pending:prompt")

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

    def test_a_card_open_below_the_idle_threshold_is_read_here_too(self):
        s = session(claims=[(REPO, "7981")], owned=[wt()], idle_min=45.0, text_at=NOW - 45 * 60)
        for mode in ("shadow", "apply"):
            t = dict(s)
            self.assertTrue(decide(t, dict(LIVE, DONE_RELEASE=mode), card="OPEN"))
            self.assertNotIn("done_release_shadow", t)
            self.assertNotIn("done_release_close", t)

    def test_a_held_card_whose_step_is_owed_or_unknown(self):
        s = session()
        self.assertKept(s, "held-unknown:#11371", held=JSON_HELD_CLEAR)

    def test_a_routed_session_and_a_blocked_one(self):
        s = session()
        cfg = dict(LIVE, DISPATCH_FILE="x", _routes={"11371": (s["tmux"], NOW - 60)})
        for mode in ("shadow", "apply"):
            t = dict(s)
            keep = decide(t, dict(cfg, DONE_RELEASE=mode))
            self.assertIn("routed:#11371", keep)
            self.assertNotIn("done_release_shadow", t)
        t = session(last_text="BLOCKED:#555 waits for a person\n\n" + DONE)
        decide(t, dict(LIVE, DONE_RELEASE="apply"))
        self.assertNotIn("done_release_close", t)

    def test_a_failure_in_the_trial_keeps_the_session_and_says_so(self):
        s = session(last_text="Please confirm the approval.\n\n" + DONE)
        with World(), mock.patch.object(reaper, "held_gate", side_effect=RuntimeError("boom")):
            keep = reaper.decide(s, dict(LIVE, DONE_RELEASE="apply"), NOW)
        self.assertEqual(keep, ["waiting"])
        self.assertIn("RuntimeError: boom", s["done_release_error"])
        self.assertNotIn("done_release_close", s)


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
        self.assertEqual(keep, ["protected"])
        s = session(tmux="infra-tools", name="infra-tools", claims=[(REPO, "7981")], owned=[wt()])
        with World(search=(0, "false 0"), card="CLOSED"):
            self.assertEqual(reaper.decide(s, self.every_path(DONE_RELEASE="off", DONE_GRACE="off", STATE_DONE="off"),
                                           NOW), [])

    def test_infra_is_an_exact_name_and_the_others_are_prefixes(self):
        cfg = self.every_path()
        for name in ("infra-tools", "infrastructure", "my-infra", "anyfas", "relay-sop", "relay-sops-1"):
            with self.subTest(name=name):
                self.assertFalse(reaper.protected(cfg, name))
                self.assertFalse(reaper.never_close({"tmux": name}, cfg))
        s = session(tmux="infra-tools", name="infra-tools")
        self.assertEqual(decide(s, cfg), [])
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
    def rows(self, *entries, cfg=None, cards="CLOSED"):
        seen = [(s, keep, outcome) for s, keep, outcome in entries]
        with mock.patch.object(reaper, "issue_state", return_value=cards), mock.patch.object(reaper, "issue_comments",
                                                                                              return_value=[]):
            return reaper.done_held_rows(seen, cfg or dict(LIVE), NOW)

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
                self.assertFalse(self.rows((self.done(3.0), keep, "keep"))[0]["excused"])

    def test_a_protected_or_never_close_name_is_listed_and_excused(self):
        cfg = dict(LIVE, PROTECT="keep-*", NEVER_CLOSE="uiux*")
        got = self.rows(*[(self.done(5.0, tmux=n, name=n), ["protected"], "keep") for n in ("infra", "keep-x", "uiux-1")],
                        cfg=cfg)
        self.assertEqual([(r["tmux"], r["excused"]) for r in got], [("infra", True), ("keep-x", True), ("uiux-1", True)])

    def test_only_a_session_past_the_alert_hours_after_its_own_done_with_every_card_closed_is_listed(self):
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
        self.assertIn("would-close: done release (shadow): overrode check-by-open", line)
        applied = session()
        decide(applied, dict(LIVE, DONE_RELEASE="apply"))
        self.assertIn("done release (apply): overrode check-by-open",
                      reaper.report_line(dict(applied, descendants=0), [], "reaped, verified"))

    def test_the_close_paths_list_it_with_its_mode_candidates_and_acted(self):
        a, b = session(), session(tmux="b")
        decide(a)
        decide(b, dict(LIVE, DONE_RELEASE="apply"))
        rows = reaper.path_rows(LIVE, True, [(a, ["check-by-open"], "would-close")], [], 0, [], 0)
        self.assertEqual(rows["DONE_RELEASE"], ("shadow", 1, 0))
        rows = reaper.path_rows(dict(LIVE, DONE_RELEASE="apply"), True,
                                [(a, ["check-by-open"], "would-close"), (b, [], "reaped, verified")], [], 0, [], 0)
        self.assertEqual(rows["DONE_RELEASE"], ("apply", 1, 1))
        self.assertTrue(any(l.startswith("- DONE_RELEASE: shadow; candidates 1; acted 0 (reports only")
                            for l in reaper.path_lines(reaper.path_rows(LIVE, True, [(a, ["x"], "would-close")],
                                                                        [], 0, [], 0))))

    def test_the_close_log_names_the_rule_and_its_own_threshold(self):
        s = session(idle_min=45.0)
        decide(s, dict(LIVE, DONE_RELEASE="apply"))
        info = reaper.close_info(s, dict(LIVE, DONE_RELEASE="apply"), NOW)
        self.assertEqual((info["reason"], info["threshold"], info["said_done"]), ("done-release", 30, True))


class NotMineComment(unittest.TestCase):
    """The close comments on the held card as not mine, and releases nothing: the dispatcher resumes the session."""

    def test_the_held_card_gets_a_not_mine_comment_and_no_release(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        cfg = dict(LIVE, DONE_RELEASE="apply", REAPED_DIR=str(d / "reaped"), CLOSED_LOG=str(d / "closed.md"))
        s = session(claims=[(REPO, "7981")], owned=[wt()])
        self.assertEqual(decide(s, cfg), [])
        claims, not_mine = reaper.close_claims(s, cfg)
        self.assertEqual(sorted(n for _, n in claims), ["11371", "7981"])
        with mock.patch.object(reaper, "oracle_json", return_value=JSON_HELD), \
             mock.patch.object(reaper, "oracle_brief", return_value=BRIEF_HELD), \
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
    """DONE_RELEASE counts clean rounds like the other shadow paths and writes `DONE_RELEASE=apply` itself."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text("APPLY=1\nDONE_RELEASE=shadow\nSTATE_DONE=off\nORACLE_NOT_MINE=off\nDONE_GRACE=off\n"
                             "BARE_TMUX=off\nBG_STOP=off\n")
        self.sdir = self.tmp / "state"
        self.sdir.mkdir()
        patcher = mock.patch.object(reaper, "CONFIG", self.live)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, i, sids, status="idle", active=1):
        seen = []
        for sid in sids:
            s = {"sid": sid, "tmux": f"t-{sid}", "status": status, "idle_min": 90, "status_at": active,
                 "done_release_shadow": {"overrode": ["waiting"], "cards": {}}}
            seen.append((s, ["waiting"], "would-close"))
        return reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.sdir, NOW + i * 1800,
                                    False, {}, {})

    def counter(self):
        return json.loads(reaper.rounds_path(self.sdir, self.live).read_text())["DONE_RELEASE"]

    def test_it_is_a_shadow_source_counted_by_the_existing_rule(self):
        self.assertIn("DONE_RELEASE", reaper.SHADOW_SOURCES)
        self.assertNotIn("DONE_RELEASE", reaper.PR_ONLY_SOURCES)
        self.assertTrue(reaper._source_hit({"done_release_shadow": {"overrode": ["waiting"], "cards": {}}}, "DONE_RELEASE"))
        self.assertFalse(reaper._source_hit({}, "DONE_RELEASE"))

    def test_five_clean_rounds_over_three_sessions_write_apply(self):
        lines = []
        for i in range(7):
            lines += self.sweep(i, ("a", "b", "c"))
        self.assertIn("DONE_RELEASE=apply", self.live.read_text())
        self.assertEqual(self.counter()["streak"], 5)  # the first round has nothing to verify; the flip ends the counting
        self.assertEqual(sum("FLIP: DONE_RELEASE=apply" in l for l in lines), 1)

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
        patches = [mock.patch.object(reaper, "HOME", self.tmp), mock.patch.object(reaper, "CONFIG", self.live),
                   mock.patch.object(reaper, "gather", return_value=self.sessions()),
                   mock.patch.object(reaper, "reap", reap),
                   mock.patch.object(reaper, "recover_exiting", return_value=[]),
                   mock.patch.object(reaper, "alert"), mock.patch.object(reaper, "oracle_claims", return_value=[]),
                   mock.patch.object(reaper, "held_checkbys", side_effect=lambda *a: ["UNKNOWN"]),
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
        self.assertIn("would-close: done release (shadow): overrode check-by-unknown", row)
        self.assertIn("would-close", row)
        self.assertIn("- DONE_RELEASE: shadow; candidates 1; acted 0 (reports only, closes nothing)", report)
        self.assertNotIn("done release", next(l for l in report.splitlines() if l.startswith("| infra |")))
        self.assertNotIn("done release", next(l for l in report.splitlines() if l.startswith("| work |")))
        self.assertIn("- DONE_RELEASE=shadow: 0/5 clean rounds", report)
        doc = json.loads(self.live_file.read_text())
        by = {r["tmux"]: r for r in doc["done_held"]}
        self.assertEqual(sorted(by), ["infra", "kaka-10669", "work"])
        self.assertEqual((by["kaka-10669"]["sid"], by["kaka-10669"]["excused"], by["kaka-10669"]["hours"]),
                         (SID[:8], False, 3.0))
        self.assertEqual(by["kaka-10669"]["keeps"], ["check-by-unknown"])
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
        self.assertIn("done release (apply): overrode check-by-unknown", row)
        self.assertIn("- DONE_RELEASE: apply; candidates 0; acted 1", report)
        self.assertNotIn("DONE_RELEASE=shadow:", report)

    def test_off_changes_nothing_for_the_session(self):
        rc, report = self.run_main("DONE_RELEASE=off\n")
        self.assertNotIn("done release", report)
        self.assertIn("- DONE_RELEASE: off; candidates 0; acted 0", report)


if __name__ == "__main__":
    unittest.main()
