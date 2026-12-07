#!/usr/bin/env python3
"""stima-api#12322: a claim is held by a session that can act on it.

1. Liveness: a tmux session is live only when one of its panes has a running agent (`claude`) in its process tree; a pane
   that runs `sleep`, or is dead, makes it `no-agent`. The pane rows and the process table are injected.
2. Grace, then release: the first sighting of a `no-agent` session is a row in a state file; its cards are released
   through the dead-claim path only NO_AGENT_GRACE_HOURS after that, once per card, with a comment that names the
   session, its last handoff comment on the card, the `claude --resume` line of a pause file and an unpushed branch.
3. Shadow first: NO_AGENT_RELEASE=shadow posts nothing and changes no claim; it writes one report line.
4. DONE_GRACE: a session the done-alive alert names counts toward the promotion counter.

Run: python3 tests/test_session_reaper_no_agent.py"""

import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_session_reaper_dead_claims as dc  # noqa: E402

reaper = dc.reaper
NOW, H, REPO = dc.NOW, dc.H, dc.REPO
SID = "941f6b0d"
CLAUDE = "/Users/x/.local/share/claude/versions/2.1.323 --dangerously-skip-permissions"


def table(*rows):
    """{pid: (ppid, lstart, command)} from (pid, ppid, command) rows."""
    return {pid: (ppid, "Mon Dec  7 00:00:00 2026", cmd) for pid, ppid, cmd in rows}


ACT = NOW - 100 * H  # session_activity: long before every sighting below
PANES = (f"skill-audit\t$10\t100\t0\t{ACT}\n"      # runs `exec sleep 2147483647`
         f"iam-backup\t$11\t200\t1\t{ACT}\n"       # pane is dead (status 143): its pid is gone
         f"kaka-10669\t$12\t300\t0\t{ACT}\n"       # zsh with a claude child
         f"kaka-10669\t$12\t310\t0\t{ACT}\n")      # a second pane, a bare shell
TABLE = table((100, 1, "sleep 2147483647"), (300, 1, "-zsh"), (301, 300, CLAUDE), (310, 1, "-zsh"))


def one(cmds, dead="0"):
    """pane_agents() of one pane whose tree is `cmds` (a chain: each the child of the one before)."""
    rows = [(10 + i, 1 if i == 0 else 9 + i, c) for i, c in enumerate(cmds)]
    return reaper.pane_agents(f"x\t$1\t10\t{dead}\t{ACT}\n", table(*rows))["x"]["agent"]


class HandoffQuote(unittest.TestCase):
    def test_a_quoted_handoff_is_inline_code_without_markers_or_backticks(self):
        body = ("Claimed by x (abcdef12)\n<!-- session-status:v1 -->\ncheck-by 2026-12-08T00:00Z: `read` @someone\n"
                "```\nfenced\n```")
        comments = [{"id": 1, "body": "Claimed by Claude Code session abcdef12 (x)"},
                    {"id": 2, "body": body, "createdAt": "2026-12-07T00:00:00Z"}]
        got = reaper.no_agent_handoff(comments, "abcdef12-0000", "x", 1)
        self.assertEqual(got, "2026-12-07T00:00:00Z: `Claimed by x (abcdef12) / check-by 2026-12-08T00:00Z: 'read' @someone`")
        self.assertIsNone(reaper.CHECKBY_STAMP_RE.search(reaper.INLINE_CODE_RE.sub("", got)))

    def released(self, body):
        comments = [{"id": 1, "body": "claim"}, {"id": 2, "body": body, "createdAt": "2026-12-07T00:00:00Z"}]
        handoff = reaper.no_agent_handoff(comments, "abcdef12-0000", "x", 1)
        return handoff, reaper.no_agent_comment({"session": "abcdef12-0000", "name": "x"}, "x", "IC_1", NOW, handoff, "", [])

    def test_an_unclosed_html_comment_cannot_carry_a_check_by_out_of_the_quote(self):
        handoff, comment = self.released("handoff abcdef12: check-by 2026-12-09T00:00Z rerun the window <!--")
        self.assertIn("check-by 2026-12-09T00:00Z", handoff)
        self.assertNotIn("<", handoff)
        readable = reaper.INLINE_CODE_RE.sub("", re.sub(r"(?s)<!--.*?(?:-->|\Z)", "", comment))
        self.assertIsNone(reaper.CHECKBY_STAMP_RE.search(readable), readable)
        self.assertIsNone(reaper.CHECKBY_STAMP_RE.search(reaper.INLINE_CODE_RE.sub("", reaper._outside_code(comment))))

    def test_a_marker_joined_by_removing_a_comment_is_not_quoted(self):
        handoff, comment = self.released("abcdef12 session-reaper-<!--x-->dead-claim:other:IC_9 -->")
        self.assertEqual(handoff, "")
        self.assertEqual(comment.count(reaper.DEAD_CLAIM_MARK), 1)

    def test_a_comment_that_is_only_markup_is_no_handoff(self):
        comments = [{"id": 1, "body": "claim"}, {"id": 2, "body": "<!-- abcdef12 -->", "createdAt": "t"}]
        self.assertEqual(reaper.no_agent_handoff(comments, "abcdef12-0000", "x", 1), "")


class Liveness(unittest.TestCase):
    def test_a_sleeping_pane_is_no_agent_and_a_claude_child_is_live(self):
        got = reaper.pane_agents(PANES, TABLE)
        self.assertEqual({n: v["agent"] for n, v in got.items()},
                         {"skill-audit": False, "iam-backup": False, "kaka-10669": True})
        self.assertEqual(got["skill-audit"]["id"], "$10")

    def test_only_the_certain_forms_are_no_agent(self):
        self.assertFalse(one(["sleep 2147483647"]))           # exec sleep
        self.assertFalse(one(["-zsh"]))                       # a bare shell with no child
        self.assertFalse(one(["/bin/zsh", "sleep 600"]))       # a shell over sleep
        self.assertFalse(one(["claude"], dead="1"))           # a dead pane, whatever tmux last saw
        self.assertFalse(reaper.pane_agents(f"x\t$1\t10\t1\t{ACT}\n", {})["x"]["agent"])

    def test_a_shell_running_a_script_or_a_command_is_not_empty(self):
        self.assertTrue(one(["-zsh", "bash ./wait-and-merge.sh 12322", "sleep 60"]))  # a waiter script
        self.assertTrue(one(["zsh -c until gh pr checks 1; do sleep 60; done", "sleep 60"]))
        self.assertFalse(one(["-zsh", "sleep 3600"]))
        self.assertFalse(one(["/bin/zsh -l", "sleep 3600"]))
        self.assertFalse(one(["sleep 2147483647"]))
        self.assertFalse(one(["-zsh", "login -pfl u /bin/zsh"]))  # read as before

    def test_an_agent_outside_the_local_tree_is_never_no_agent(self):
        self.assertTrue(one(["-zsh", "ssh ibx-box -t tmux attach -t work"]))
        self.assertTrue(one(["-zsh", "docker exec -it dev claude"]))
        self.assertTrue(one(["-zsh", "mosh box -- claude --resume abc"]))
        self.assertTrue(one(["-zsh", "node /opt/bin/codex"]))
        self.assertTrue(one(["-zsh", "vim notes.md"]))
        # a live pane whose pid ps does not list is unknown, not empty
        self.assertTrue(reaper.pane_agents(f"x\t$1\t10\t0\t{ACT}\n", {})["x"]["agent"])

    def test_unreadable_tmux_or_ps_reads_nothing(self):
        with mock.patch.object(reaper, "tmux", return_value=(1, "")):
            self.assertIsNone(reaper.read_pane_agents())
        with mock.patch.object(reaper, "tmux", return_value=(0, PANES)), \
             mock.patch.object(reaper, "ps_table", side_effect=reaper.subprocess.TimeoutExpired("ps", 60)):
            self.assertIsNone(reaper.read_pane_agents())


class Base(dc.Base):
    def setUp(self):
        super().setUp()
        self.cfg.update(STATE_DIR=str(self.d), NO_AGENT_RELEASE="apply", NO_AGENT_GRACE_HOURS="6",
                        NO_AGENT_PAUSE_FILES=str(self.d / "paused-*.tsv"))
        self.tmux = {"skill-audit", "iam-backup", "kaka-10669"}
        self.state = ({"kaka-10669"}, set())
        self.branches = []
        p = mock.patch.object(reaper, "no_agent_branches", side_effect=lambda cfg, sid: list(self.branches))
        p.start()
        self.addCleanup(p.stop)
        meta = mock.patch.dict(reaper.CLAIMED_META, {n: {"title": f"card {n}", "labels": []} for n in (101, 102, 103)},
                               clear=True)  # what search_claimed() read
        meta.start()
        self.addCleanup(meta.stop)

    def sight(self, now, panes=PANES, tab=TABLE):
        return reaper.no_agent_sessions(self.cfg, now, reaper.pane_agents(panes, tab))

    def release(self, world, now, panes=PANES, tab=TABLE, apply=True):
        na = self.sight(now, panes, tab)
        with mock.patch.object(reaper, "read_pane_agents", return_value=reaper.pane_agents(panes, tab)), \
             mock.patch.object(reaper, "oracle_brief", return_value=None):
            return self.run_pass_at(world, now, apply, na)

    def run_pass_at(self, world, now, apply, na):
        mods = types.SimpleNamespace(claimant=dc.stub_claimant)
        with mock.patch.object(reaper, "read_tmux_names", return_value=self.tmux), \
             mock.patch.object(reaper, "read_state_live", return_value=self.state), \
             mock.patch.object(reaper, "load_oracle", return_value=mods), \
             mock.patch.object(reaper, "search_claimed", side_effect=world.search), \
             mock.patch.object(reaper, "read_comment_batches", side_effect=world.batch), \
             mock.patch.object(reaper, "fresh_comments", side_effect=world.fresh), \
             mock.patch.object(reaper, "comment", side_effect=world.comment):
            return reaper.release_dead_claims(self.cfg, now, apply, noagent=na)

    def world(self):
        return dc.World({101: [dc.claim("IC_1", SID, "skill-audit", 60, "claude")],
                         102: [dc.claim("IC_2", SID, "skill-audit", 60, "claude"),
                               {"id": "IC_3", "createdAt": dc.iso(NOW - 50 * H),
                                "body": f"STATUS paused\nsession: {SID}\nhandoff: branch push refused; work in worktree"}],
                         103: [dc.claim("IC_4", "aabbccdd", "kaka-10669", 60, "claude")]})


class GraceThenRelease(Base):
    def test_state_file_one_row_per_session_and_an_agent_again_removes_it(self):
        self.sight(NOW)
        rows = reaper.read_no_agent_state(reaper.no_agent_state_path(self.cfg))
        self.assertEqual(set(rows), {"skill-audit", "iam-backup"})
        self.assertEqual(rows["skill-audit"], ("$10", NOW))
        self.sight(NOW + H)  # first sighting stays
        self.assertEqual(reaper.read_no_agent_state(reaper.no_agent_state_path(self.cfg))["skill-audit"][1], NOW)
        back = TABLE | table((101, 100, CLAUDE))  # skill-audit runs claude again
        self.sight(NOW + 2 * H, PANES, back)
        self.assertEqual(set(reaper.read_no_agent_state(reaper.no_agent_state_path(self.cfg))), {"iam-backup"})

    def test_no_release_before_the_grace_one_per_card_after_none_next_round(self):
        w = self.world()
        self.release(w, NOW)
        self.release(w, NOW + 5 * H)
        self.assertEqual(w.posted, [])
        r = self.release(w, NOW + 6 * H + 60)
        self.assertEqual(sorted(int(ref[1]) for ref, _ in w.posted), [101, 102])
        self.assertEqual(sorted(x[0] for x in r["released"]), [101, 102])
        self.release(w, NOW + 7 * H)
        self.assertEqual(len(w.posted), 2)

    def test_the_comment_names_session_handoff_resume_and_branch(self):
        (self.d / "paused-1205.tsv").write_text(
            "time_tpe\tpid\tsession\tsession_id\thandoff_note\tresume\n"
            f"20:39:29\t40896\tskill-audit\t{SID}\tidle 20:38\tclaude --resume {SID}\n")
        self.branches = ["claude/1-skill-audit"]
        w = self.world()
        self.release(w, NOW)
        self.release(w, NOW + 7 * H)
        body = dict((int(ref[1]), b) for ref, b in w.posted)[102]
        self.assertTrue(body.startswith(f"Released by claude session {SID} (skill-audit)"), body)
        self.assertIn("`skill-audit`", body)
        self.assertIn("no `claude` process", body)
        self.assertIn("handoff: branch push refused", body)
        self.assertIn(f"claude --resume {SID}", body)
        self.assertIn("claude/1-skill-audit", body)
        self.assertIn("<!-- session-reaper-dead-claim:skill-audit:IC_2 -->", body)
        b101 = dict((int(ref[1]), b) for ref, b in w.posted)[101]
        self.assertIn("no handoff comment", b101)


class Invariants(Base):
    def test_a_session_with_a_running_claude_is_never_released(self):
        w = self.world()
        # an old row for kaka-10669 (left by a bad earlier round) must not release it while claude runs
        path = reaper.no_agent_state_path(self.cfg)
        reaper.write_no_agent_state(path, {"kaka-10669": ("$12", NOW - 100 * H)})
        self.release(w, NOW)
        self.release(w, NOW + 7 * H)
        self.assertNotIn(103, [int(ref[1]) for ref, _ in w.posted])
        self.assertNotIn("kaka-10669", reaper.read_no_agent_state(path))

    def test_a_name_a_live_session_carries_is_never_released(self):
        self.state = ({"skill-audit"}, set())  # sessions.json: a live claude named skill-audit
        w = self.world()
        self.release(w, NOW)
        self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])

    def test_resumed_between_read_and_post_is_not_released(self):
        w = self.world()
        self.sight(NOW)
        na = self.sight(NOW + 7 * H)
        back = TABLE | table((101, 100, CLAUDE))
        with mock.patch.object(reaper, "read_pane_agents", return_value=reaper.pane_agents(PANES, back)), \
             mock.patch.object(reaper, "oracle_brief", return_value=None):
            self.run_pass_at(w, NOW + 7 * H, True, na)
        self.assertEqual(w.posted, [])

    def test_shadow_posts_nothing_changes_no_claim_and_writes_one_line(self):
        self.cfg["NO_AGENT_RELEASE"] = "shadow"
        w = self.world()
        before = json.dumps(w.issues, sort_keys=True)
        self.release(w, NOW)
        r = self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])
        self.assertEqual(json.dumps(w.issues, sort_keys=True), before)
        self.assertEqual(r["released"], [])
        lines = [n for n in r["notes"] if n.startswith("no-agent release")]
        self.assertEqual(len(lines), 1, r["notes"])
        self.assertIn("skill-audit (2 card(s)): #101, #102", lines[0])
        self.assertIn("shadow", lines[0])
        self.assertIn("before check-by holds", lines[0])

    def test_shadow_reads_no_check_by_for_no_agent_cards(self):
        self.cfg["NO_AGENT_RELEASE"] = "shadow"
        w = self.world()
        del w.issues[103]  # the live session's card: the plain dead-claim path may ask about it
        with mock.patch.object(reaper, "checkby_state", side_effect=AssertionError("check-by read in shadow")):
            self.release(w, NOW)
            r = self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])
        self.assertTrue(any("skill-audit (2 card(s))" in n for n in r["notes"]), r["notes"])

    def test_a_helmway_card_is_never_released_whatever_the_session_is_called(self):
        w = self.world()
        meta = {101: {"title": "Index the HELMWAY corpus", "labels": []},
                102: {"title": "fix a thing", "labels": ["area:helmway"]}}
        with mock.patch.dict(reaper.CLAIMED_META, meta, clear=True):
            self.release(w, NOW)
            r = self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])
        self.assertTrue(any("Helmway" in n and "#101" in n for n in r["notes"]), r["notes"])

    def test_a_card_the_search_did_not_describe_is_kept(self):
        w = self.world()
        with mock.patch.dict(reaper.CLAIMED_META, {102: {"title": "fix a thing", "labels": []}}, clear=True):
            self.release(w, NOW)
            r = self.release(w, NOW + 7 * H)
        self.assertEqual([int(ref[1]) for ref, _ in w.posted], [102])
        self.assertEqual(len([n for n in r["notes"] if "#101" in n and "title and labels not read" in n]), 1, r["notes"])

    def test_no_agent_never_is_never_due(self):
        self.cfg["NO_AGENT_NEVER"] = "skill-*"
        w = self.world()
        self.release(w, NOW)
        self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])

    def test_apply_with_dead_claims_shadow_posts_nothing(self):
        self.cfg["DEAD_CLAIMS"] = "shadow"
        w = self.world()
        self.release(w, NOW)
        r = self.release(w, NOW + 7 * H)
        self.assertEqual(w.posted, [])
        self.assertEqual(r["released"], [])

    def test_the_marker_keeps_the_claimants_own_case(self):
        w = dc.World({101: [dc.claim("IC_1", SID, "Skill-Audit", 60, "claude")]})
        self.release(w, NOW)
        self.release(w, NOW + 7 * H)
        self.assertEqual(len(w.posted), 1)
        self.assertIn("<!-- session-reaper-dead-claim:Skill-Audit:IC_1 -->", w.posted[0][1])
        w.issues[101].append(dc.claim("IC_1", SID, "Skill-Audit", 0, "claude"))  # the same claim reads again
        self.release(w, NOW + 8 * H)
        self.assertEqual(len(w.posted), 1)

    def test_nothing_typed_and_no_worktree_or_branch_removed(self):
        calls = []

        def fake_run(cmd, timeout=30, cwd=None):
            calls.append(list(cmd))
            return 1, ""
        w = self.world()
        with mock.patch.object(reaper, "run", side_effect=fake_run):
            self.release(w, NOW)
            self.release(w, NOW + 7 * H)
        flat = [" ".join(map(str, c)) for c in calls]
        for bad in ("send-keys", "kill-session", "kill-pane", "worktree remove", "branch -D", "branch -d", "push"):
            self.assertFalse(any(bad in c for c in flat), (bad, flat))
        self.assertEqual(len(w.posted), 2)


class Sightings(Base):
    def test_a_new_tmux_id_restarts_the_grace(self):
        self.sight(NOW)
        other = PANES.replace("skill-audit\t$10", "skill-audit\t$99")
        na = self.sight(NOW + 7 * H, other)
        self.assertIn("skill-audit", na["young"])
        self.assertEqual(reaper.read_no_agent_state(reaper.no_agent_state_path(self.cfg))["skill-audit"],
                         ("$99", NOW + 7 * H))

    def test_activity_between_rounds_moves_the_first_sighting(self):
        self.sight(NOW)
        busy = PANES.replace(f"skill-audit\t$10\t100\t0\t{ACT}", f"skill-audit\t$10\t100\t0\t{NOW + 3 * H}")
        na = self.sight(NOW + 7 * H, busy)
        self.assertIn("skill-audit", na["young"])
        self.assertEqual(reaper.read_no_agent_state(reaper.no_agent_state_path(self.cfg))["skill-audit"][1], NOW + 3 * H)


class MainPass(unittest.TestCase):
    def test_unreadable_panes_skip_the_no_agent_part_and_say_so(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        conf = d / "r.conf"
        conf.write_text(f"APPLY=1\nSTATE_DIR={d}\nREPORT={d / 'report.md'}\nREAPED_DIR={d / 'reaped'}\n"
                        f"CLOSED_LOG={d / 'closed.md'}\nIDLE_LIST_HOURS=0\nBARE_TMUX=off\n")
        res = {"released": [], "would": [], "young": [], "alive": 0, "deferred": [], "unreadable": "", "notes": []}
        with mock.patch.object(reaper, "CONFIG", conf), \
             mock.patch.object(reaper, "read_pane_agents", return_value=None), \
             mock.patch.object(reaper, "release_dead_claims", return_value=res) as ran, \
             mock.patch.object(reaper, "gather", return_value=[]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                reaper.main(["--config", str(conf)])
        self.assertIsNone(ran.call_args.kwargs["noagent"])
        self.assertIn("no-agent release: tmux or ps not readable", (d / "report.md").read_text())
        logged = [l for l in out.getvalue().splitlines() if "no-agent release" in l]
        self.assertEqual(len(logged), 1, out.getvalue())
        self.assertRegex(logged[0], r"^session-reaper \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ no-agent release: tmux or ps not readable")


class Promotion(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.live = self.tmp / "session-reaper.conf"
        self.live.write_text("APPLY=1\nDONE_GRACE=shadow\nSTATE_DONE=off\nORACLE_NOT_MINE=off\nBARE_TMUX=off\n"
                             "BG_STOP=off\nNO_AGENT_RELEASE=shadow\n")
        p = mock.patch.object(reaper, "CONFIG", self.live)
        p.start()
        self.addCleanup(p.stop)

    def counter(self):
        return json.loads(reaper.rounds_path(self.tmp, self.live).read_text())

    def test_a_done_alive_session_past_idle_minutes_is_not_a_done_grace_candidate(self):
        # DONE_GRACE=apply changes only the 5-60 minute window; a session hours past IDLE_MINUTES is no evidence for it
        for i in range(7):
            sid = f"d{i % 3}aaaaaa"
            s = {"sid": sid, "tmux": f"done-{i % 3}", "status": "idle", "idle_min": 300, "status_at": 1,
                 "claims": [], "text_at": NOW + i * 1800 - 3 * H, "prompt_at": 0,
                 "last_text": "all merged\nSESSION-DONE: nothing left"}
            seen = [(s, ["not-foreground"], "keep")]
            with mock.patch.object(reaper, "claim_card_state", return_value="closed"):
                alive = reaper.done_alive(seen, reaper.load_config(self.live), NOW + i * 1800)
            self.assertEqual(len(alive), 1)
            self.assertFalse(reaper._source_hit(s, "DONE_GRACE"))
            reaper.shadow_rounds(reaper.load_config(self.live), str(self.live), seen, self.tmp, NOW + i * 1800, False, {})
        self.assertEqual(self.counter()["DONE_GRACE"]["sessions"], [])
        self.assertNotIn("DONE_GRACE=apply", self.live.read_text())

    def test_no_agent_release_never_promotes_itself(self):
        cfg = reaper.load_config(self.live)
        for i in range(8):
            lines = reaper.shadow_rounds(cfg, str(self.live), [], self.tmp, NOW + i * 1800, False, {})
            self.assertFalse(any("NO_AGENT" in x for x in lines), lines)
        self.assertNotIn("NO_AGENT_RELEASE", self.counter())
        self.assertNotIn("NO_AGENT_RELEASE=apply", self.live.read_text())


if __name__ == "__main__":
    unittest.main()
