#!/usr/bin/env python3
"""Isolated safety tests for the dev-server reaper: every keep rule, and what it stops."""

import calendar
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "shell" / "dev-server-reaper.py"
spec = importlib.util.spec_from_file_location("dev_server_reaper", SOURCE)
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

HOUR = 3600
DAY = 24 * HOUR
NOW = time.mktime(time.strptime("Sun Oct  4 12:00:00 2026", "%a %b %d %H:%M:%S %Y"))
OLD = "Tue Sep 29 20:48:04 2026"
NEW = "Sun Oct  4 11:30:00 2026"
WT = Path("/wt/docs-m9")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.rows = {}
        self.ports = {}
        self.cwds = {}
        self.worktrees = {WT / "site": WT}
        self.claims = set()
        # Owners a session still inside its grace period names. The worktree starts here, so a
        # test is about its own rule and not about its session having ended; the ended-owner
        # tests clear it.
        self.recent = {WT}
        self.connections = {443}
        self.forwarded = set()
        self.short = (False, "")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        # The session-name sources (registry, job records, name map, transcripts) live under a HOME of the
        # test's own, and the environment's session ids are a fixture: {pid: session id}, None for a failed ps.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        (self.home / ".claude" / "sessions").mkdir(parents=True)
        # env_scan's answer: self.env {pid: session id} (None: ps failed), self.panes {pid: TMUX_PANE}, every
        # process readable unless named in self.unreadable (True: no process is).
        self.env = {}
        self.panes = {}
        self.unreadable = set()
        self.live_pids = {4242}
        for patcher in (mock.patch.dict(os.environ, {"HOME": str(self.home)}),
                        mock.patch.dict(os.environ, {"CC_DJ_PROC_AGE_BOUND_STATE_DIR": ""}),
                        mock.patch.object(reaper, "env_scan", side_effect=self.fake_scan),
                        mock.patch.object(reaper, "pid_alive", side_effect=lambda pid: pid in self.live_pids)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent = []
        self.claim_calls = []
        self.socket_pids = set()
        # What proves an owner ended, beyond a missing claim: a worktree untouched for 3 days,
        # a session transcript unwritten for 24h with nothing holding it open.
        self.idle = {}             # worktree -> seconds since anything touched it (default 10 days)
        self.written = set()       # session ids whose transcript is recent or held open
        self.worktree_calls = []
        for name, fake in (("processes", lambda: dict(self.rows)),
                           ("listening", lambda: dict(self.ports)),
                           ("cwd", lambda pid: self.cwds.get(pid)),
                           ("linked_worktree", self.fake_linked),
                           ("worktree_idle", lambda wt, now: self.idle.get(wt, 10 * DAY)),
                           ("transcripts_ended", lambda sids, now: {x for x in sids if x not in self.written}),
                           ("connected", lambda: set(self.connections) or None),
                           ("served_ports", lambda: set(self.forwarded)),
                           ("pressure", lambda: self.short),
                           ("claimed", self.fake_claimed),
                           ("claim_level", self.fake_level),
                           ("sockets", lambda pid: pid in self.socket_pids)):
            patcher = mock.patch.object(reaper, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_scan(self, rows=None):
        if self.env is None:
            return None
        pids = rows or self.rows
        return {"owners": dict(self.env), "panes": dict(self.panes), "runs": {}, "repos": {}, "actions": {},
                "readable": {pid: self.unreadable is not True and pid not in self.unreadable for pid in pids}}

    def fake_linked(self, path):
        self.worktree_calls.append(path)
        return self.worktrees.get(path)

    def fake_claimed(self, worktree, janitor, timeout=900):
        self.claim_calls.append(worktree)
        return worktree in self.claims

    def fake_level(self, key, janitor, timeout=900):
        self.claim_calls.append(key)
        return 2 if key in self.claims else 1 if key in self.recent else 0

    def server(self, root, port=8811, ppid=1, lstart=OLD, cmd=None, where=WT / "site", pgid=None):
        """A launcher root, its wrangler child and its workerd grandchild."""
        cmd = cmd or f"npm run preview --port {port} --ip 0.0.0.0"
        pgid = pgid or root
        self.rows[root] = (ppid, pgid, 1000, lstart, cmd)
        self.rows[root + 1] = (root, pgid, 2000, lstart, "node wrangler dev")
        self.rows[root + 2] = (root + 1, pgid, 500000, lstart, "workerd serve --inspector-addr=localhost:9229")
        self.ports[root + 2] = {9229}
        self.cwds[root] = where

    def run_reap(self, apply=True, now=NOW):
        def send(pid, sig):
            self.sent.append((pid, sig))
            if sig == signal.SIGTERM:
                self.rows.pop(pid, None)
        return reaper.reap(apply=apply, min_age=6 * HOUR, grace=0, now=now,
                           janitor=Path("/janitor"), send=send, sleep=lambda s: None,
                           state_dir=self.state, idle_hours=12)

    def terms(self):
        return sorted(p for p, s in self.sent if s == signal.SIGTERM)


class ReaperTest(Fixture):
    def test_unserved_tree_is_stopped_whole(self):
        self.server(100)
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_duplicates_that_lost_the_bind_all_go_and_the_server_stays(self):
        self.server(100)
        self.server(200)
        self.server(300)
        self.ports[302] = {8811, 9230}
        self.run_reap()
        self.assertEqual(self.terms(), [100, 101, 102, 200, 201, 202])

    def test_report_mode_signals_nothing(self):
        self.server(100)
        self.assertEqual(self.run_reap(apply=False), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_tree_serving_its_port_is_kept(self):
        self.server(100)
        self.ports[101] = {8811}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_an_attached_launcher_is_kept(self):
        self.server(100, ppid=55)
        self.rows[55] = (1, 55, 10, OLD, "-zsh")
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_no_port_on_the_command_line_is_kept(self):
        self.server(100, cmd="node ./node_modules/.bin/vite")
        self.server(200, cmd="npm run dev")
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_an_unknown_launcher_is_kept(self):
        self.server(100, cmd="/bin/bash sup.sh --port 8811")
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_a_young_server_is_kept(self):
        self.server(100, lstart=NEW)
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_an_agent_in_the_process_group_keeps_it(self):
        self.server(100)
        self.rows[900] = (1, 100, 10, OLD, "/Users/x/.local/bin/claude --resume abc")
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_a_primary_checkout_is_kept(self):
        self.server(100, where=Path("/repo/primary"))
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_an_unreadable_cwd_is_kept(self):
        self.server(100)
        del self.cwds[100]
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_a_claimed_worktree_is_kept(self):
        self.server(100)
        self.claims.add(WT)
        self.run_reap()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.claim_calls, [WT])

    def test_duplicates_ask_the_janitor_once(self):
        self.server(100)
        self.server(200)
        self.run_reap()
        self.assertEqual(self.claim_calls, [WT])

    def test_a_reused_pid_is_not_signalled(self):
        self.server(100)
        original = reaper.processes.side_effect
        calls = []

        def swapped():
            # The scan and the recheck see the server; by the time it signals, pid 102 is a
            # new process.
            calls.append(1)
            rows = original()
            if len(calls) > 2:
                rows[102] = (101, 100, 1, NEW, "something else")
            return rows
        reaper.processes.side_effect = swapped
        self.run_reap()
        self.assertNotIn(102, self.terms())

    def test_a_tmux_server_carrying_a_dev_command_is_not_a_launcher(self):
        self.server(100, cmd="tmux new-session -d npm run dev --port 5173")
        self.rows[105] = (100, 105, 10, OLD, "/Users/x/.local/bin/claude")
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_an_agent_inside_the_tree_keeps_it(self):
        self.server(100)
        self.rows[103] = (100, 103, 10, OLD, "/Users/x/.local/bin/claude --resume abc")
        self.assertEqual(self.run_reap(apply=False), (0, 0))
        self.run_reap()
        self.assertEqual(self.sent, [])

    def test_a_server_that_moved_off_a_taken_port_is_serving(self):
        self.server(100, port=5173)
        self.ports[777] = {5173}
        self.ports[102] = {9229, 5174}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_server_that_moved_stays_serving_after_its_port_frees(self):
        self.server(100, port=5173)
        self.ports[102] = {9229, 5174}
        self.assertEqual(self.run_reap(), (0, 0))

    def test_a_sibling_holding_the_port_does_not_make_a_duplicate_serving(self):
        self.server(100)
        self.server(200)
        self.ports[202] = {8812, 9230}   # a sibling that moved: its port, not this tree's
        self.ports[102] = {9229, 52011}
        self.run_reap()
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_a_new_child_bound_to_the_port_at_the_recheck_keeps_the_tree(self):
        self.server(100)
        scans = []
        original = reaper.processes.side_effect

        def restarted():
            scans.append(1)
            rows = original()
            if len(scans) > 1:
                rows[150] = (101, 100, 10, NEW, "workerd serve")
            return rows
        reaper.processes.side_effect = restarted
        reaper.listening.side_effect = lambda: {**self.ports, 150: {8811}} if len(scans) > 1 else dict(self.ports)
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_server_that_binds_before_the_signal_is_kept(self):
        self.server(100)
        scans = []

        def later():
            scans.append(1)
            return dict(self.ports) if len(scans) == 1 else {**self.ports, 102: {8811}}
        reaper.listening.side_effect = later
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_member_it_may_not_signal_is_named_and_the_rest_continue(self):
        self.server(100)
        self.server(200)

        def send(pid, sig):
            if pid == 101:
                raise PermissionError
            self.sent.append((pid, sig))
            if sig == signal.SIGTERM:
                self.rows.pop(pid, None)
        reaped = reaper.reap(apply=True, min_age=6 * HOUR, grace=0, now=NOW, janitor=Path("/j"),
                             send=send, sleep=lambda s: None, state_dir=self.state)
        self.assertEqual(reaped, (2, 2))
        self.assertEqual(self.terms(), [100, 102, 200, 201, 202])

    def test_a_never_kill_pid_and_its_descendants_are_not_signalled(self):
        # The tree's middle member is listed, so it and its child stay; the root, which is
        # not descended from it, is still stopped, and each refusal is named.
        self.server(100)
        self.server(200)
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "101"}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.run_reap()
        self.assertEqual(self.terms(), [100, 200, 201, 202])
        self.assertIn("never-kill 101\n", out.getvalue())
        self.assertIn("never-kill 102\n", out.getvalue())

    def test_the_never_kill_rule(self):
        parents = {10: 1, 11: 10, 12: 11, 20: 1, 30: 99}
        keep = {10}
        self.assertTrue(reaper.never_kill(10, parents, keep))
        self.assertTrue(reaper.never_kill(12, parents, keep))
        self.assertFalse(reaper.never_kill(20, parents, keep))
        self.assertFalse(reaper.never_kill(30, parents, keep))
        self.assertTrue(reaper.never_kill(20, {}, keep), "an unreadable table protects")
        self.assertFalse(reaper.never_kill(20, {}, set()), "an empty list protects nothing")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CC_NEVER_KILL_PIDS", None)
            self.assertEqual(reaper.never_kill_pids(), {70987, 4565})
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": ""}):
            self.assertEqual(reaper.never_kill_pids(), set())
        with mock.patch.dict(os.environ, {"CC_NEVER_KILL_PIDS": "5, 6 7"}):
            self.assertEqual(reaper.never_kill_pids(), {5, 6, 7})

    def cra(self, root, port=3633):
        self.server(root, cmd="node ./node_modules/.bin/react-scripts start")
        self.ports[root + 2] = {port}

    def aged_marker(self, root, hours, last_sample=0.5):
        """Unused since `hours` ago, last sampled `last_sample` hours ago."""
        begun = int(reaper.started(OLD))
        marker = self.state / f"{root}-{begun}"
        marker.write_text(f"{NOW - last_sample * HOUR}\n")
        old = NOW - hours * HOUR
        os.utime(marker, (old, old))

    def test_an_unused_cra_server_is_first_recorded_then_stopped_after_12h(self):
        self.cra(100)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertTrue(any(self.state.iterdir()))
        self.aged_marker(100, 11)
        self.assertEqual(self.run_reap(), (0, 0))
        self.aged_marker(100, 13)
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_hourly_samples_accumulate_and_a_gap_starts_over(self):
        self.cra(100)
        for hour in range(0, 13):
            self.assertEqual(self.run_reap(apply=False, now=NOW + hour * HOUR), (0, 1 if hour >= 12 else 0))
        self.assertEqual(self.run_reap(apply=False, now=NOW + 16 * HOUR), (0, 0))   # 3h gap

    def test_a_sample_does_not_move_the_start(self):
        self.cra(100)
        self.aged_marker(100, 5)
        self.run_reap(apply=False)
        marker = next(self.state.iterdir())
        self.assertAlmostEqual(marker.stat().st_mtime, NOW - 5 * HOUR, delta=1)

    def test_a_connection_resets_the_idle_record(self):
        self.cra(100)
        self.aged_marker(100, 13)
        self.connections.add(3633)
        self.run_reap()
        self.connections.discard(3633)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_cra_server_published_by_a_review_front_is_kept(self):
        self.cra(100)
        self.aged_marker(100, 13)
        self.rows[500] = (1, 500, 10, OLD, f"node /x/tailnet_review.mjs {WT} 3157")
        self.ports[500] = {3157}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])
        del self.rows[500], self.ports[500]          # the review ends: the 12h start over
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_review_front_started_by_the_recheck_keeps_it(self):
        self.cra(100)
        self.aged_marker(100, 13)
        scans = []
        original = reaper.processes.side_effect

        def front_appears():
            scans.append(1)
            rows = original()
            if len(scans) > 1:
                rows[500] = (1, 500, 10, NEW, f"node /x/tailnet_review.mjs {WT} 3157")
            return rows
        reaper.processes.side_effect = front_appears
        reaper.listening.side_effect = lambda: {**self.ports, 500: {3157}} if len(scans) > 1 else dict(self.ports)
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_the_stacks_own_api_running_from_the_worktree_is_not_a_publisher(self):
        self.cra(100)
        self.aged_marker(100, 13)
        self.rows[600] = (1, 600, 10, OLD, f"{WT}/.local-stack/api")
        self.ports[600] = {3632}
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_sibling_dev_server_in_the_same_worktree_is_not_a_publisher(self):
        self.server(100)
        self.rows[700] = (1, 700, 10, OLD, f"node {WT}/node_modules/react-scripts/scripts/start.js")
        self.ports[700] = {3579}
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_cra_server_behind_tailscale_serve_is_kept(self):
        self.cra(100)
        self.aged_marker(100, 13)
        self.forwarded = {3633}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_unreadable_tailscale_keeps_it(self):
        self.cra(100)
        self.aged_marker(100, 13)
        reaper.served_ports.side_effect = lambda: None
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_listening_server_nobody_uses_goes_after_the_window(self):
        self.server(100, cmd="node ./node_modules/.bin/next dev --port 8811")
        self.rows[101] = (100, 100, 2000, OLD, "next-server (v15.5.0)")
        self.ports[101] = {8811}
        self.assertEqual(self.run_reap(), (0, 0))       # first seen: recorded, kept
        self.aged_marker(100, 11)
        self.assertEqual(self.run_reap(), (0, 0))
        self.aged_marker(100, 13)
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_a_listening_server_with_a_connection_is_serving_and_starts_over(self):
        self.server(100, cmd="node ./node_modules/.bin/next dev --port 8811")
        self.rows[101] = (100, 100, 2000, OLD, "next-server (v15.5.0)")
        self.ports[101] = {8811}
        self.aged_marker(100, 13)
        self.connections.add(8811)
        self.assertEqual(self.run_reap(), (0, 0))
        self.connections.discard(8811)
        self.assertEqual(self.run_reap(), (0, 0))       # the record started over
        self.assertEqual(self.sent, [])

    def test_a_connection_on_the_inspector_port_alone_does_not_count_for_a_named_port(self):
        self.server(100, cmd="node ./node_modules/.bin/next dev --port 8811")
        self.rows[101] = (100, 100, 2000, OLD, "next-server (v15.5.0)")
        self.ports[101] = {8811}
        self.aged_marker(100, 13)
        self.connections.add(9229)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_under_memory_pressure_the_window_is_three_hours(self):
        self.server(100, cmd="node ./node_modules/.bin/next dev --port 8811")
        self.rows[101] = (100, 100, 2000, OLD, "next-server (v15.5.0)")
        self.ports[101] = {8811}
        self.aged_marker(100, 4)
        self.assertEqual(self.run_reap(), (0, 0))
        self.short = (True, "swap free 900M")
        self.assertEqual(self.run_reap(), (1, 1))

    def test_pressure_keeps_its_three_hour_window_and_never_touches_a_published_tree(self):
        self.cra(100)
        self.aged_marker(100, 2)
        self.short = (True, "memory pressure level 4")
        self.assertEqual(self.run_reap(), (0, 0))
        self.aged_marker(100, 4)
        self.forwarded = {3633}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_server_that_started_listening_by_the_recheck_is_kept(self):
        self.server(100)
        scans = []

        def later():
            scans.append(1)
            return dict(self.ports) if len(scans) == 1 else {**self.ports, 102: {9229, 8811}}
        reaper.listening.side_effect = later
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_listening_server_without_hot_reload_is_serving(self):
        for root, cmd in ((100, "node ./node_modules/.bin/next start --port 8811"),
                          (200, "node ./node_modules/.bin/vite preview --port 8812"),
                          (300, "npm run preview --port 8813")):
            self.server(root, cmd=cmd)
            self.ports[root] = {int(cmd.rsplit(" ", 1)[1])}   # the launcher itself serves
            self.aged_marker(root, 13)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_npm_run_dev_running_vite_is_judged_by_what_it_runs(self):
        self.server(100, cmd="npm run dev -- --port 5173")
        self.rows[101] = (100, 100, 2000, OLD, "node /wt/node_modules/.bin/vite --port 5173")
        self.ports[102] = {9229, 5173}
        self.aged_marker(100, 13)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_hot_reload_server_that_came_up_by_the_recheck_is_kept_though_unused(self):
        self.server(100, cmd="node ./node_modules/.bin/next dev --port 8811")
        self.rows[101] = (100, 100, 2000, OLD, "next-server (v15.5.0)")
        scans = []

        def later():
            scans.append(1)
            return dict(self.ports) if len(scans) == 1 else {**self.ports, 101: {8811}}
        reaper.listening.side_effect = later
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_mixed_tree_is_judged_by_what_serves_the_measured_port(self):
        self.server(100, cmd="npm run dev --port=8787")
        self.rows[101] = (100, 100, 2000, OLD, "node /wt/node_modules/.bin/concurrently vite 'wrangler dev --port 8787'")
        self.rows[103] = (101, 100, 2000, OLD, "node /wt/node_modules/.bin/vite --port 5173")
        self.rows[104] = (101, 100, 2000, OLD, "node /wt/node_modules/.bin/wrangler dev --port 8787")
        self.rows[105] = (104, 100, 2000, OLD, "workerd serve")
        self.ports[103] = {5173}
        self.ports[105] = {8787}
        self.connections.add(5173)
        self.aged_marker(100, 13)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_vite_with_flags_before_preview_is_not_hot(self):
        self.assertFalse(reaper.hot_reload({1: (0, 1, 1, OLD, "node /x/vite --mode staging preview --port 4173")}, [1]))
        self.assertTrue(reaper.hot_reload({1: (0, 1, 1, OLD, "node /x/vite --mode staging --port 5173")}, [1]))

    def test_a_marker_that_is_not_a_number_starts_over(self):
        self.cra(100)
        marker = self.state / f"100-{int(reaper.started(OLD))}"
        marker.write_text("²\n")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(float(marker.read_text()), NOW)

    def test_markers_of_gone_trees_are_pruned(self):
        (self.state / "999-123").touch()
        self.run_reap()
        self.assertFalse((self.state / "999-123").exists())

    def test_a_cra_server_with_a_connection_is_serving(self):
        self.cra(100)
        self.connections.add(3633)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_cra_server_connected_by_the_recheck_is_kept(self):
        self.cra(100)
        self.aged_marker(100, 13)
        calls = []

        def later():
            calls.append(1)
            return {443} if len(calls) == 1 else {443, 3633}
        reaper.connected.side_effect = later
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_unreadable_connections_keep_a_cra_server(self):
        self.cra(100)
        self.aged_marker(100, 13)
        self.connections.clear()
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_survivors_of_term_get_kill(self):
        self.server(100)
        reaper.reap(apply=True, min_age=6 * HOUR, grace=0, now=NOW, janitor=Path("/j"),
                    send=lambda pid, sig: self.sent.append((pid, sig)), sleep=lambda s: None,
                    state_dir=self.state)
        self.assertEqual(sorted(p for p, s in self.sent if s == signal.SIGKILL), [100, 101, 102])

    def test_scan_failures_keep_everything(self):
        self.server(100)
        reaper.listening.side_effect = lambda: None
        with self.assertRaises(RuntimeError):
            self.run_reap()
        reaper.listening.side_effect = lambda: dict(self.ports)
        reaper.processes.side_effect = lambda: None
        with self.assertRaises(RuntimeError):
            self.run_reap()
        self.assertEqual(self.sent, [])


ESBUILD = f"{WT}/site/node_modules/wrangler/node_modules/@esbuild/darwin-arm64/bin/esbuild --service=0.27.3 --ping"


SID = "d0c1504a-1111-4222-8333-444455556666"
LIVE_SID = "7f116ef5-06f7-4403-8e86-43bb0f3e9eab"
SCRATCH = f"/private/tmp/claude-501/-Users-stimaclaw-GitHub-stima-api/{SID}/scratchpad"


class EndedOwnerTest(Fixture):
    """2026-11-17: 23 dev servers 4 to 35 days old, each kept by a rule that could never end:
    a `tailscale serve` entry, `next start`, or a path under a scratchpad. A tree whose owner
    has ended goes; one whose owner lives, or cannot be told, stays."""

    def setUp(self):
        super().setUp()
        self.recent.clear()           # the owner has ended unless a test says otherwise
        self.forwarded = {4162}
        # An ended session leaves its transcript; with no title record in it, its name is established as none.
        for sid in (SID, LIVE_SID):
            path = self.home / ".claude" / "projects" / "-p" / f"{sid}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")

    def next_dev(self, root=100, port=4162, **kw):
        self.server(root, cmd=f"node ./node_modules/.bin/next dev --hostname 127.0.0.1 --port {port}", **kw)
        self.rows[root + 1] = (root, root, 2000, OLD, "next-server (v16.4.3)")
        self.ports[root + 1] = {port}

    def standalone(self, root=200, port=4400, sid=SID, where=None):
        """`next start` from a standalone copy in a dead session's scratchpad."""
        self.server(root, cmd=f"node ./node_modules/.bin/next start --port {port}",
                    where=where or Path(f"/private/tmp/claude-501/-p/{sid}/scratchpad/standalone-1/next"))
        self.ports[root] = {port}

    def proxy(self, root=300, port=4166, sid=SID, wrapped=True):
        """`node frameproxy.mjs` from a scratchpad, under the zsh -c the Bash tool ran."""
        node = f"node /private/tmp/claude-501/-p/{sid}/scratchpad/frameproxy{port}.mjs"
        if wrapped:
            self.rows[root] = (1, root, 1000, OLD, f"/bin/zsh -c source /x/snap.sh && eval '{node}' < /dev/null")
            self.rows[root + 1] = (root, root, 3000, OLD, node)
        else:
            self.rows[root + 1] = (1, root, 3000, OLD, node)
        self.ports[root + 1] = {port}

    # worktree dev server published by tailscale serve (23 of 23 on 2026-11-17 were)
    def test_a_published_dev_server_whose_session_ended_is_stopped(self):
        self.next_dev()
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_a_published_dev_server_inside_the_grace_period_is_kept(self):
        self.next_dev()
        self.recent.add(WT)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_published_dev_server_a_live_session_claims_is_kept(self):
        self.next_dev()
        self.claims.add(WT)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_an_ended_owner_with_a_connection_is_kept(self):
        self.next_dev()
        self.connections.add(4162)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_an_ended_owner_with_a_review_front_is_kept(self):
        self.next_dev()
        self.rows[500] = (1, 500, 10, OLD, f"node /x/tailnet_review.mjs {WT} 4162")
        self.ports[500] = {4162}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_an_unreadable_tailscale_does_not_keep_an_ended_owner_and_is_not_asked(self):
        self.next_dev()
        reaper.served_ports.side_effect = lambda: None
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_connection_made_by_the_recheck_keeps_an_ended_owner(self):
        self.next_dev()
        calls = []

        def appears():
            calls.append(1)
            return {4162} if len(calls) > 1 else {443}
        reaper.connected.side_effect = appears
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    # next start in a dead session's scratchpad (cwd is no worktree)
    def test_next_start_in_a_dead_sessions_scratchpad_is_stopped(self):
        self.standalone()
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [200, 201, 202])
        self.assertEqual(self.claim_calls, [SID])

    def test_next_start_in_a_live_sessions_scratchpad_is_kept(self):
        self.standalone(sid=LIVE_SID)
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_next_start_in_a_scratchpad_of_a_recent_session_is_kept(self):
        self.standalone()
        self.recent.add(SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_next_start_with_a_connection_is_kept(self):
        self.standalone()
        self.connections.add(4400)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_next_start_outside_any_worktree_or_scratchpad_is_kept(self):
        self.standalone(where=Path("/Users/x/Downloads/site"))
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.claim_calls, [])

    def test_next_start_in_a_live_worktree_whose_session_is_over_but_recent_is_kept(self):
        self.server(100, cmd="node ./node_modules/.bin/next start --port 4400")
        self.ports[100] = {4400}
        self.recent.add(WT)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_next_start_in_a_worktree_whose_session_ended_is_stopped(self):
        self.server(100, cmd="node ./node_modules/.bin/next start --port 4400")
        self.ports[100] = {4400}
        self.assertEqual(self.run_reap(), (1, 1))

    # node proxy.mjs / frameproxy.mjs from a dead session's scratchpad
    def test_a_scratchpad_proxy_of_a_dead_session_is_stopped_with_its_shell(self):
        self.proxy()
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [300, 301])
        self.assertEqual(self.claim_calls, [SID])

    def test_a_scratchpad_proxy_with_no_wrapper_is_stopped(self):
        self.proxy(wrapped=False)
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [301])

    def test_a_scratchpad_proxy_of_a_live_session_is_kept(self):
        self.proxy(sid=LIVE_SID)
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_scratchpad_proxy_of_a_recent_session_is_kept(self):
        self.proxy()
        self.recent.add(SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_scratchpad_proxy_still_attached_to_its_shell_is_kept(self):
        self.proxy()
        self.rows[300] = (55, 300, 1000, OLD, self.rows[300][4])
        self.rows[55] = (1, 55, 10, OLD, "claude --dangerously-skip-permissions")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_scratchpad_proxy_with_a_client_is_kept(self):
        self.proxy()
        self.connections.add(4166)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_scratchpad_process_that_listens_nowhere_is_not_a_server(self):
        self.proxy()
        self.ports.clear()
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.claim_calls, [])

    def test_a_listening_process_with_no_scratchpad_path_is_not_judged(self):
        self.rows[400] = (1, 400, 1000, OLD, "node /Users/x/tools/proxy.mjs")
        self.ports[400] = {4166}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.claim_calls, [])

    def test_a_tmux_server_carrying_a_scratchpad_pane_is_not_a_server_root(self):
        self.proxy()
        self.rows[300] = (1, 300, 1000, OLD, "tmux new-session -d node frameproxy")
        self.rows[301] = (300, 300, 3000, OLD, self.rows[301][4])
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_young_scratchpad_proxy_is_kept(self):
        self.proxy()
        self.rows[301] = (300, 300, 3000, NEW, self.rows[301][4])
        self.rows[300] = (1, 300, 1000, NEW, self.rows[300][4])
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_janitor_that_cannot_say_keeps_the_tree(self):
        self.standalone()
        reaper.claim_level.side_effect = lambda *a, **k: 2
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    # a live session's proxy forwards to it: the port is in its script, not on its command line
    def proxy_script(self, body, sid=LIVE_SID, name="frameproxy8478.mjs"):
        directory = Path(self.state) / "claude-501" / "-p" / sid / "scratchpad"
        directory.mkdir(parents=True, exist_ok=True)
        script = directory / name
        script.write_text(body)
        return script

    def fronting_proxy(self, body="const TARGET = 4162, PORT = 4164;\n", pid=800, **kw):
        script = self.proxy_script(body, **kw)
        self.rows[pid] = (1, pid, 3000, OLD, f"node {script}")
        self.ports[pid] = {4164}
        return script

    def test_a_server_a_live_sessions_proxy_forwards_to_is_kept(self):
        self.next_dev()
        self.fronting_proxy()
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_port_on_the_proxys_command_line_is_enough(self):
        self.next_dev()
        self.rows[800] = (1, 800, 3000, OLD, f"node /private/tmp/claude-501/-p/{LIVE_SID}/scratchpad/p.mjs --to 4162")
        self.ports[800] = {4164}
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_proxy_in_a_live_worktree_forwards_too(self):
        self.next_dev()
        other = Path("/wt/other")
        script = Path(self.state) / "wt" / "proxy.mjs"
        script.parent.mkdir()
        script.write_text("const TARGET = 4162;")
        self.worktrees[script.parent] = other
        self.rows[800] = (1, 800, 3000, OLD, f"node {script}")
        self.ports[800] = {4164}
        self.claims.add(other)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_proxy_whose_owner_has_ended_does_not_keep_it(self):
        self.next_dev()
        self.fronting_proxy()
        self.assertEqual(self.run_reap(), (2, 2))     # the server, and the dead session's proxy
        self.assertEqual(self.terms(), [100, 101, 102, 800])

    def test_a_proxy_whose_session_is_only_inside_its_grace_period_keeps_it(self):
        # The janitor lists a running claude without its session id on the command line as
        # RECENT, never LIVE: the 2026-11-17 proxies of 7f116ef5 were exactly that.
        self.next_dev()
        self.fronting_proxy()
        self.recent.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_proxy_that_does_not_listen_does_not_keep_it(self):
        self.next_dev()
        self.fronting_proxy()
        self.ports.pop(800)
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_proxy_naming_another_port_or_a_longer_number_does_not_keep_it(self):
        self.next_dev()
        self.fronting_proxy("const TARGET = 41620, PORT = 4164, OTHER = 14162;\n")
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_script_outside_a_scratchpad_or_worktree_is_not_read(self):
        self.next_dev()
        script = Path(self.state) / "elsewhere.mjs"
        script.write_text("const TARGET = 4162;")
        self.rows[800] = (1, 800, 3000, OLD, f"node {script}")
        self.ports[800] = {4164}
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_only_the_first_64_kb_of_a_script_is_read(self):
        self.next_dev()
        self.fronting_proxy("x" * reaper.SCRIPT_BYTES + "const TARGET = 4162;\n")
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_proxy_that_appears_by_the_recheck_keeps_it(self):
        self.next_dev()
        script = self.proxy_script("const TARGET = 4162;")
        self.claims.add(LIVE_SID)
        scans = []
        original = reaper.processes.side_effect

        def proxy_appears():
            scans.append(1)
            rows = original()
            if len(scans) > 1:
                rows[800] = (1, 800, 3000, OLD, f"node {script}")
            return rows
        reaper.processes.side_effect = proxy_appears
        reaper.listening.side_effect = lambda: {**self.ports, 800: {4164}} if len(scans) > 1 else dict(self.ports)
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_a_live_proxy_keeps_an_unused_hot_reload_server_past_its_window_too(self):
        self.recent.add(WT)           # owner not ended: the idle window decides
        self.next_dev()
        self.forwarded = set()
        self.fronting_proxy()
        self.claims.add(LIVE_SID)
        marker = self.state / f"100-{int(reaper.started(OLD))}"
        marker.write_text(f"{NOW - 0.5 * HOUR}\n")
        os.utime(marker, (NOW - 13 * HOUR, NOW - 13 * HOUR))
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    # review of #175 (Opus): a missing claim is not proof the owner ended
    def test_p1_a_worktree_touched_within_three_days_is_not_ended(self):
        # A live session whose cwd is the primary checkout started `next dev`, published it for
        # review and moved on: the janitor sees no claim, but the worktree was touched yesterday.
        self.next_dev()
        self.idle[WT] = 1 * DAY
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p1_a_worktree_untouched_for_three_days_is_ended(self):
        self.next_dev()
        self.idle[WT] = 3 * DAY
        self.assertEqual(self.run_reap(), (1, 1))

    def test_p1_a_worktree_whose_idle_time_is_unknown_is_not_ended(self):
        self.next_dev()
        reaper.worktree_idle.side_effect = lambda wt, now: None
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p1_next_start_published_by_a_session_that_moved_on_is_kept(self):
        self.server(100, cmd="node ./node_modules/.bin/next start --port 4400")
        self.ports[100] = {4400}
        self.forwarded = {4400}
        self.idle[WT] = 2 * DAY
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p1_a_tree_that_serves_nothing_still_goes_without_ended_proof(self):
        self.server(100)
        self.idle[WT] = 1 * DAY
        self.assertEqual(self.run_reap(), (1, 1))

    def test_p1_a_scratchpad_whose_transcript_is_recent_or_held_open_is_not_ended(self):
        self.standalone()
        self.written.add(SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p1_both_owners_must_be_ended(self):
        # cwd in a worktree, command running a script from a scratchpad
        self.server(100, cmd=f"node {SCRATCH}/serve.mjs --port 4400")
        self.ports[100] = {4400}
        self.idle[WT] = 1 * DAY
        self.assertEqual(self.run_reap(), (0, 0))
        self.idle[WT] = 5 * DAY
        self.assertEqual(self.run_reap(), (1, 1))

    def test_p2_a_grace_owners_scratchpad_proxy_is_never_idle_reaped(self):
        self.proxy()
        self.recent.add(SID)
        for hours in (13, 40):
            marker = self.state / f"300-{int(reaper.started(OLD))}"
            marker.write_text(f"{NOW - 0.5 * HOUR}\n")
            os.utime(marker, (NOW - hours * HOUR, NOW - hours * HOUR))
            self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p2_a_grace_owners_standalone_next_start_is_never_idle_reaped(self):
        self.standalone()
        self.recent.add(SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_p2_a_cra_server_is_still_idle_reaped_after_its_window(self):
        # ANY_PORT without hot reload is the proxy's case only: react-scripts stays hot.
        self.server(100, cmd="node ./node_modules/.bin/react-scripts start")
        self.ports[101] = {3633}
        self.recent.add(WT)
        marker = self.state / f"100-{int(reaper.started(OLD))}"
        marker.write_text(f"{NOW - 0.5 * HOUR}\n")
        os.utime(marker, (NOW - 13 * HOUR, NOW - 13 * HOUR))
        self.forwarded = set()
        self.assertEqual(self.run_reap(), (1, 1))

    def test_p2b_an_argument_naming_a_dead_scratchpad_does_not_make_a_tool_a_scratchpad_server(self):
        self.rows[400] = (1, 400, 1000, OLD, f"node /Users/x/tools/proxy.mjs --out {SCRATCH}/log")
        self.ports[400] = {4166}
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(self.run_reap(), (0, 0))
        self.assertNotIn("pid=400", out.getvalue())      # not judged at all
        self.assertEqual(self.sent, [])
        self.assertEqual(self.claim_calls, [])

    def test_p2b_a_live_proxys_argument_naming_a_dead_scratchpad_does_not_decide_it(self):
        script = f"/private/tmp/claude-501/-p/{LIVE_SID}/scratchpad/p.mjs"
        self.rows[400] = (1, 400, 1000, OLD, f"node {script} --cfg {SCRATCH}/x.json")
        self.ports[400] = {4166}
        self.claims.add(LIVE_SID)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.claim_calls, [LIVE_SID])

    def test_p2b_a_child_command_naming_a_scratchpad_does_not_attribute_the_tree(self):
        self.rows[400] = (1, 400, 1000, OLD, "node /Users/x/tools/serve.mjs")
        self.rows[401] = (400, 400, 1000, OLD, f"node {SCRATCH}/helper.mjs")
        self.ports[401] = {4166}
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(self.run_reap(), (0, 0))
        self.assertNotIn("pid=400", out.getvalue())
        self.assertEqual(self.claim_calls, [])

    def test_p3_script_directories_are_resolved_once_per_run(self):
        script = self.proxy_script("const TARGET = 4162;")
        other = Path(self.state) / "wt" / "lib.mjs"
        other.parent.mkdir()
        other.write_text("x")
        self.worktrees[other.parent] = Path("/wt/other")
        self.next_dev()
        self.next_dev(root=500, port=4176)
        second = other.parent / "lib2.mjs"      # another script in the same directory
        second.write_text("x")
        self.rows[800] = (1, 800, 3000, OLD, f"node {other} {script} --data /var/db/data.bin")
        self.ports[800] = {4164}
        self.rows[801] = (1, 801, 3000, OLD, f"node {second}")
        self.ports[801] = {4165}
        self.run_reap()
        self.assertEqual(self.worktree_calls.count(other.parent), 1)
        self.assertNotIn(Path("/var/db"), self.worktree_calls)

    # the dry run
    def test_the_dry_run_lists_what_would_stop_and_signals_nothing(self):
        self.next_dev()
        self.standalone()
        self.proxy()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(self.run_reap(apply=False), (0, 3))
        self.assertEqual(self.sent, [])
        self.assertEqual(out.getvalue().count("CANDIDATE"), 3)
        self.assertIn("its session ended", out.getvalue())


class ProtectedSessionTest(Fixture):
    """Leo's prohibition (stima-api#12289, #12429): a tree of a session named AnyFast, anyfast-pricing, infra or
    relay-sop-N is listed, never stopped, in report and apply alike, through the helper the orphan reaper uses."""

    SID = "99999999-9999-4999-8999-999999999999"

    def register(self, name=None, tmux=None, sid=None):
        record = {"pid": 4242, "sessionId": sid or self.SID, "kind": "interactive"}
        record.update({k: v for k, v in (("name", name), ("tmux", tmux)) if v})
        (self.home / ".claude" / "sessions" / "4242.json").write_text(json.dumps(record))

    def reap_quietly(self, apply=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = self.run_reap(apply=apply)
        return result, out.getvalue()

    def test_a_tree_of_a_protected_session_is_listed_and_never_stopped(self):
        for apply in (True, False):
            self.sent = []
            self.server(100)
            self.env = {101: self.SID}
            self.register(name="AnyFast")
            result, out = self.reap_quietly(apply)
            self.assertEqual(self.sent, [])
            self.assertEqual(result, (0, 0))
            self.assertIn("LIST(protected: #12289 session=AnyFast age=", out)
            self.assertNotIn("CANDIDATE", out)

    def test_the_tmux_session_name_alone_protects(self):
        self.server(100)
        self.env = {100: self.SID}
        self.register(name="docs-work", tmux="Relay-SOP-12:@3.%3")
        _, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertIn("LIST(protected: #12289 session=Relay-SOP-12", out)

    def test_the_name_map_protects_a_session_that_left_the_registry(self):
        self.server(100)
        self.env = {100: self.SID}
        state = self.home / ".cc-reaper" / "state"
        state.mkdir(parents=True)
        (state / "session-names.json").write_text(json.dumps(
            {"version": 1, "sessions": {self.SID: {"name": "", "tmux": "infra", "last_seen": NOW - DAY}}}))
        _, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertIn("LIST(protected: #12289 session=infra", out)

    def test_another_name_is_still_stopped(self):
        self.server(100)
        self.env = {100: self.SID}
        self.register(name="infra-tools", tmux="my-anyfast:@1.%1")
        self.assertEqual(self.reap_quietly()[0], (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_session_ids_that_cannot_be_read_keep_the_tree(self):
        self.server(100)
        self.env = None
        result, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertEqual(result, (0, 0))
        self.assertIn("the session ids could not be read", out)

    def transcript(self, sid, lines):
        path = self.home / ".claude" / "projects" / "-x" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines))

    def test_d1_an_environment_view_with_no_environment_keeps_every_tree(self):
        self.server(100)
        self.unreadable = True
        result, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertEqual(result, (0, 0))
        self.assertIn("the session ids could not be read", out)

    def test_c1_an_id_no_source_establishes_is_listed_and_counted(self):
        self.server(100)
        self.env = {100: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}   # a cleared id: the registry names the new one
        self.register(name="AnyFast")
        result, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertEqual(result, (0, 0))
        self.assertIn("LIST(owner-name-unknown: sessions=aaaaaaaa) pid=100", out)
        self.assertIn("owner-name-unknown=1", out.splitlines()[-1])

    def test_c1_a_transcript_read_to_its_end_establishes_the_id(self):
        self.server(100)
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        self.env = {100: sid}
        self.transcript(sid, ["{}", json.dumps({"type": "custom-title", "customTitle": "docs"})])
        self.assertEqual(self.reap_quietly()[0], (1, 1))
        self.transcript(sid, [json.dumps({"type": "agent-name", "agentName": "anyfast-pricing"}),
                              json.dumps({"type": "custom-title", "customTitle": "docs"})])
        self.sent = []
        self.server(100)
        result, out = self.reap_quietly()
        self.assertEqual((result, self.sent), ((0, 0), []))
        self.assertIn("LIST(protected: #12289 session=anyfast-pricing", out)

    def test_c2_a_read_the_cap_ends_establishes_nothing(self):
        self.server(100)
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        self.env = {100: sid}
        self.transcript(sid, ["{}"] * 1000)
        with mock.patch.object(reaper, "TRANSCRIPT_READ_SECONDS", -1):
            result, out = self.reap_quietly()
        self.assertEqual((result, self.sent), ((0, 0), []))
        self.assertIn("LIST(owner-name-unknown: sessions=aaaaaaaa)", out)

    def test_c1_a_tree_with_no_id_and_no_readable_environment_is_listed(self):
        self.server(100)
        self.unreadable = {100, 101, 102}
        self.rows[999] = (1, 999, 10, OLD, "sleep 1")    # the listing itself worked for another process
        result, out = self.reap_quietly()
        self.assertEqual((result, self.sent), ((0, 0), []))
        self.assertIn("LIST(owner-name-unknown: no session id and no member's environment readable) pid=100", out)

    def test_c1_a_readable_tree_no_session_owns_is_judged_as_before(self):
        self.server(100)
        self.assertEqual(self.reap_quietly()[0], (1, 1))
        self.assertEqual(self.terms(), [100, 101, 102])

    def test_c3_a_member_in_a_live_protected_pane_protects_the_tree(self):
        self.server(100)
        self.env = {100: self.SID}
        self.register(name="pricing-batch", tmux="AnyFast:@23.%23", sid="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        self.transcript(self.SID, ["{}"])
        self.panes = {102: "%23"}
        result, out = self.reap_quietly()
        self.assertEqual((result, self.sent), ((0, 0), []))
        self.assertIn("LIST(protected: #12289 session=AnyFast", out)
        self.sent = []
        self.server(100)
        self.live_pids = set()                          # the record's claude process is gone: it names no pane
        self.assertEqual(self.reap_quietly()[0], (1, 1))

    def test_nit_a_name_is_matched_and_printed_without_control_characters(self):
        self.server(100)
        self.env = {100: self.SID}
        self.register(name="Any\x1bFast\x07", tmux="x\n:@1.%1")
        result, out = self.reap_quietly()
        self.assertEqual(self.sent, [])
        self.assertIn("LIST(protected: #12289 session=AnyFast age=", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertEqual(reaper.clean(" in fra‮\r\n"), "infra")


class NameMapTest(unittest.TestCase):
    """The name map's own failure modes (stima-api#12429): malformed files and overlapping writers."""

    SID1, SID2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".claude" / "sessions").mkdir(parents=True)
        self.state = self.home / "state"
        self.path = self.state / "session-names.json"

    def register(self, sid, name):
        (self.home / ".claude" / "sessions" / "1.json").write_text(json.dumps({"pid": 1, "sessionId": sid, "name": name}))

    def test_n4_a_number_no_float_holds_is_a_malformed_map_rewritten_on_save(self):
        self.state.mkdir()
        self.path.write_text('{"version": 1, "sessions": {"%s": {"name": "infra", "last_seen": 1%s}}}' % (self.SID1, "0" * 400))
        self.assertEqual(reaper.load_name_map(self.path, NOW), {})
        self.register(self.SID2, "docs")
        reaper.SessionNames(self.home, self.state, NOW, write=True)
        self.assertEqual(set(json.loads(self.path.read_text())["sessions"]), {self.SID2})

    def test_n4_a_map_over_its_size_cap_is_malformed(self):
        self.state.mkdir()
        self.path.write_text(json.dumps({"version": 1, "sessions": {self.SID1: {"name": "infra", "tmux": "", "last_seen": NOW}}}))
        self.assertIn(self.SID1, reaper.load_name_map(self.path, NOW))
        with mock.patch.object(reaper, "NAME_MAP_MAX_BYTES", 32):
            self.assertEqual(reaper.load_name_map(self.path, NOW), {})

    def test_n5_a_writer_that_overlaps_another_keeps_the_others_ids(self):
        self.register(self.SID1, "AnyFast")
        real_load = reaper.load_name_map
        calls = []

        def another_pass_writes_after_this_one_reads(path, now):
            found = real_load(path, now)
            if not calls:
                reaper.save_name_map(path, {self.SID2: {"name": "infra", "tmux": "", "last_seen": NOW}})
            calls.append(path)
            return found

        with mock.patch.object(reaper, "load_name_map", side_effect=another_pass_writes_after_this_one_reads):
            reaper.SessionNames(self.home, self.state, NOW, write=True)
        self.assertEqual(set(json.loads(self.path.read_text())["sessions"]), {self.SID1, self.SID2})

    def test_a_protected_name_is_never_replaced_by_one_that_is_not(self):
        self.register(self.SID1, "AnyFast")
        reaper.SessionNames(self.home, self.state, NOW, write=True)
        self.register(self.SID1, "docs")
        names = reaper.SessionNames(self.home, self.state, NOW + 60, write=True)
        self.assertEqual(json.loads(self.path.read_text())["sessions"][self.SID1]["name"], "AnyFast")
        self.assertEqual(names.protected([self.SID1]), "AnyFast")

    def test_a_registry_record_with_no_name_establishes_the_id_without_a_map_row(self):
        self.register(self.SID1, "")
        names = reaper.SessionNames(self.home, self.state, NOW, write=True)
        self.assertEqual(names.establish([self.SID1]), (None, []))
        self.assertEqual(json.loads(self.path.read_text())["sessions"], {})

    def test_c2_the_transcript_is_streamed_never_read_whole(self):
        path = self.home / ".claude" / "projects" / "-x" / f"{self.SID1}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{}\n" * 5000 + json.dumps({"type": "custom-title", "customTitle": "relay-sop-11230"}) + "\n")
        sizes = []
        real_open = open

        class Spy:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def read(self, size=-1):
                sizes.append(size)
                return self.handle.read(size)

        with mock.patch("builtins.open", side_effect=lambda p, mode="r", *a, **k: Spy(real_open(p, mode, *a, **k))
                        if str(p) == str(path) else real_open(p, mode, *a, **k)), \
                mock.patch.object(reaper, "TRANSCRIPT_CHUNK", 1024):
            found = reaper.transcript_names(self.home, self.SID1, time.monotonic() + 60)
        self.assertEqual(found, ("protected", "relay-sop-11230"))
        self.assertTrue(sizes and all(0 < s <= 1024 for s in sizes), sizes[:5])

    def test_the_orphan_reaper_uses_this_implementation(self):
        source = (SOURCE.parent / "orphan-process-reaper.py").read_text()
        self.assertIn("dsr.SessionNames(", source)
        self.assertIn("PROTECTED_SESSION = dsr.PROTECTED_SESSION", source)


class StaleServeTest(Fixture):
    def lines(self, apply=False):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.run_reap(apply=apply)
        return [l for l in out.getvalue().splitlines() if l.startswith("STALE-SERVE")]

    def test_a_forward_to_a_port_nobody_listens_on_is_listed(self):
        self.ports[900] = {4162}
        self.forwarded = {4162, 4176}
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("backend port 4176", self.lines()[0])

    def test_nothing_is_listed_when_every_backend_listens(self):
        self.ports[900] = {4162}
        self.forwarded = {4162}
        self.assertEqual(self.lines(), [])

    def test_a_probe_that_cannot_answer_lists_nothing(self):
        self.ports[900] = {4162}
        self.forwarded = {4176}
        reaper.served_ports.side_effect = lambda: None
        self.assertEqual(self.lines(), [])
        reaper.served_ports.side_effect = lambda: set(self.forwarded)
        reaper.listening.side_effect = lambda: None
        self.assertEqual(reaper.stale_serves(), [])

    def test_listing_changes_nothing_in_either_mode(self):
        self.ports[900] = {4162}
        self.forwarded = {4176}
        with mock.patch.object(reaper.subprocess, "run", side_effect=AssertionError("ran a command")):
            self.assertEqual(len(self.lines(apply=False)), 1)
            self.assertEqual(len(self.lines(apply=True)), 1)
        self.assertEqual(self.sent, [])


class EvidenceTest(unittest.TestCase):
    """What proves an owner ended: the transcript and the worktree, read for real."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "projects"
        (self.projects / "-p").mkdir(parents=True)
        patcher = mock.patch.object(reaper, "PROJECTS", self.projects)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = time.time()

    def transcript(self, sid, age):
        path = self.projects / "-p" / f"{sid}.jsonl"
        path.write_text("{}\n")
        os.utime(path, (self.now - age, self.now - age))
        return path

    def lsof(self, held=(), rc=None):
        out = "".join(f"p{pid}\nn{path}\n" for pid, path in held)
        result = mock.Mock(returncode=(1 if not out else 0) if rc is None else rc, stdout=out)
        return mock.patch.object(reaper.subprocess, "run", return_value=result)

    def test_a_transcript_unwritten_for_a_day_and_not_held_is_ended(self):
        self.transcript(SID, 25 * HOUR)
        with self.lsof() as run:
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), {SID})
        self.assertEqual(run.call_count, 1)

    def test_a_recent_transcript_is_not_ended_and_needs_no_lsof(self):
        self.transcript(SID, 23 * HOUR)
        with self.lsof() as run:
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), set())
        self.assertEqual(run.call_count, 0)

    def test_a_missing_transcript_is_not_proof(self):
        with self.lsof():
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), set())

    def test_a_transcript_a_process_holds_open_is_not_ended(self):
        path = self.transcript(SID, 30 * HOUR)
        with self.lsof(held=[(77, path)]):
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), set())

    def test_one_lsof_serves_every_session_and_names_who_holds_what(self):
        a, b = SID, "aaaaaaaa-1111-4222-8333-444455556666"
        pa, pb = self.transcript(a, 30 * HOUR), self.transcript(b, 30 * HOUR)
        with self.lsof(held=[(77, pb)]) as run:
            self.assertEqual(reaper.transcripts_ended({a, b}, self.now), {a})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(sorted(run.call_args[0][0][-2:]), sorted([str(pa), str(pb)]))

    def test_an_lsof_that_cannot_answer_is_not_proof(self):
        self.transcript(SID, 30 * HOUR)
        with self.lsof(rc=2):
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), set())
        with mock.patch.object(reaper.subprocess, "run", side_effect=OSError("no lsof")):
            self.assertEqual(reaper.transcripts_ended({SID}, self.now), set())

    def git(self, repo, *args, when=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        if when:
            env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = f"@{int(when)} +0000"
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

    def repo(self, commit_age=10 * DAY):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        (repo / "a.txt").write_text("a")
        self.git(repo, "add", "a.txt")
        self.git(repo, "commit", "-q", "-m", "a", when=self.now - commit_age)
        os.utime(repo / "a.txt", (self.now - 10 * DAY,) * 2)
        return repo

    def test_a_clean_old_worktree_is_idle_since_its_commit(self):
        repo = self.repo(commit_age=10 * DAY)
        idle = reaper.worktree_idle(repo, self.now)
        self.assertTrue(10 * DAY - 5 <= idle <= 10 * DAY + 5, idle)

    def test_a_commit_a_changed_file_or_a_stack_file_is_a_touch(self):
        repo = self.repo(commit_age=1 * DAY)
        self.assertLess(reaper.worktree_idle(repo, self.now), 1 * DAY + 5)
        repo = self.root / "repo"
        # old commit, then each other signal on its own
        for name in ("modified", "untracked", "stack"):
            shutil_target = self.root / name
            shutil_target.mkdir()
            self.git(shutil_target, "init", "-q")
            (shutil_target / "a.txt").write_text("a")
            self.git(shutil_target, "add", "a.txt")
            self.git(shutil_target, "commit", "-q", "-m", "a", when=self.now - 10 * DAY)
            os.utime(shutil_target / "a.txt", (self.now - 10 * DAY,) * 2)
            if name == "modified":
                (shutil_target / "a.txt").write_text("b")
            elif name == "untracked":
                (shutil_target / "new.txt").write_text("n")
            else:
                (shutil_target / ".local-stack").mkdir()
                (shutil_target / ".local-stack" / "api.pid").write_text("1")
            self.assertLess(reaper.worktree_idle(shutil_target, self.now), 60, name)

    def test_an_ignored_file_is_not_a_touch(self):
        repo = self.repo(commit_age=10 * DAY)
        (repo / ".gitignore").write_text(".next/\n")
        self.git(repo, "add", ".gitignore")
        self.git(repo, "commit", "-q", "-m", "ignore", when=self.now - 10 * DAY)
        os.utime(repo / ".gitignore", (self.now - 10 * DAY,) * 2)
        (repo / ".next").mkdir()
        (repo / ".next" / "cache").write_text("x")
        self.assertGreater(reaper.worktree_idle(repo, self.now), 9 * DAY)

    def test_a_directory_git_cannot_read_has_no_idle_time(self):
        self.assertIsNone(reaper.worktree_idle(self.root / "nowhere", self.now))
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(reaper.worktree_idle(plain, self.now))


class ClaimLevelTest(unittest.TestCase):
    def level(self, stdout, rc=0, own=None):
        result = mock.Mock(returncode=rc, stdout=stdout)
        env = {"CLAUDE_CODE_SESSION_ID": own} if own else {}
        with mock.patch.object(reaper.subprocess, "run", return_value=result), \
             mock.patch.dict(reaper.os.environ, env, clear=True):
            return reaper.claim_level(SID, Path("/janitor"))

    def test_levels(self):
        head = "CLAIMS session_grace_hours=24\n"
        self.assertEqual(self.level(head), 0)
        self.assertEqual(self.level(head + f"LIVE\tharness=Claude\tid={SID}\tcwd=/x\n"), 2)
        self.assertEqual(self.level(head + f"RECENT\tharness=Claude\tid={SID}\tstate=transcript\tcwd=/x\t"
                                           "last_activity=t\tage=5s\tremaining=100s\n"), 1)
        self.assertEqual(self.level(head + f"RECENT\tharness=Claude\tid={SID}\tstate=transcript\tcwd=/x\t"
                                           "last_activity=t\tage=9s\tremaining=0s\n"), 0)
        self.assertEqual(self.level(head + "RECENT\tharness=Claude\tid=a\tcwd=/x\n"), 1)   # no grace figure: claims
        self.assertEqual(self.level(head + "RECENT_TOOL\tid=a\tremaining=9s\tscope=x\n"
                                           "LIVE_TOOL\tharness=Codex\tid=b\tpath=/x\tscope=x\n"), 2)

    def test_failure_and_garbage_cannot_say(self):
        self.assertEqual(self.level("", rc=2), 2)
        self.assertEqual(self.level("ERROR\tharness=Claude\n"), 2)
        with mock.patch.object(reaper.subprocess, "run",
                               side_effect=reaper.subprocess.TimeoutExpired("janitor", 900)):
            self.assertEqual(reaper.claim_level(SID, Path("/janitor")), 2)

    def test_p3_the_session_running_the_reaper_is_not_excluded_from_its_own_claim(self):
        head = "CLAIMS x\n"
        self.assertEqual(self.level(head + "LIVE\tharness=Claude\tid=me\tcwd=/x\n", own="me"), 2)
        self.assertEqual(self.level(head + "RECENT\tharness=Claude\tid=me\tcwd=/x\tremaining=9s\n", own="me"), 1)

    def test_own_session_does_not_count(self):
        self.assertEqual(self.level(f"CLAIMS x\nLIVE_TOOL\tharness=Claude\tid=me\tpath=/x\tscope=x\n", own="me"), 0)


class ScratchTest(unittest.TestCase):
    def test_a_session_id_is_read_from_a_scratchpad_or_task_path_only(self):
        for text in (f"/private/tmp/claude-501/-p/{SID}/scratchpad/a.mjs",
                     f"/tmp/claude-501/-p/{SID}/tasks/x.output",
                     f"node /private/tmp/claude-501/-Users-x-y/{SID}"):
            self.assertEqual(reaper.scratch_sessions(None, [text]), {SID}, text)
        for text in (f"/Users/x/{SID}/scratchpad/a.mjs", f"/private/tmp/claude-501/{SID}/a",
                     "/private/tmp/claude-501/-p/not-a-session-id/scratchpad/a.mjs", "node proxy.mjs"):
            self.assertEqual(reaper.scratch_sessions(None, [text]), set(), text)

    def test_the_working_directory_names_a_session_too(self):
        self.assertEqual(reaper.scratch_sessions(Path(SCRATCH) / "standalone-1" / "next", []), {SID})
        self.assertEqual(reaper.scratch_sessions(Path(SCRATCH), []), {SID})
        self.assertEqual(reaper.scratch_sessions(None, []), set())


class EsbuildTest(Fixture):
    """An esbuild --service whose wrangler dev died, reparented to launchd."""

    def esbuild(self, pid, ppid=1, pgid=None, lstart=OLD, cmd=ESBUILD, where=WT):
        self.rows[pid] = (ppid, pgid or pid - 1, 13000, lstart, cmd)
        self.cwds[pid] = where
        self.worktrees[WT] = WT

    def test_an_orphaned_esbuild_service_is_stopped(self):
        self.esbuild(7171)
        self.assertEqual(self.run_reap(), (1, 1))
        self.assertEqual(self.terms(), [7171])

    def test_report_mode_lists_it_and_signals_nothing(self):
        self.esbuild(7171)
        self.assertEqual(self.run_reap(apply=False), (0, 1))
        self.assertEqual(self.sent, [])

    def test_orphans_sharing_a_group_all_go_with_one_claim_check(self):
        self.esbuild(30608, pgid=4234)
        self.esbuild(84624, pgid=4234)
        self.esbuild(7171)
        self.assertEqual(self.run_reap(), (3, 3))
        self.assertEqual(self.terms(), [7171, 30608, 84624])
        self.assertEqual(self.claim_calls, [WT])

    def test_a_dot_bin_esbuild_counts(self):
        self.esbuild(7171, cmd=f"{WT}/node_modules/.bin/esbuild --service=0.19.2 --ping")
        self.assertEqual(self.run_reap(), (1, 1))

    def test_a_live_parent_keeps_it(self):
        self.esbuild(7171, ppid=7000)
        self.rows[7000] = (1, 7000, 10, OLD, "node /x/wrangler-dist/cli.js dev")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_launcher_in_its_group_keeps_it(self):
        self.esbuild(7171, pgid=7098)
        self.rows[7098] = (1, 7098, 10, OLD, "node /x/node_modules/.bin/wrangler dev")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_an_agent_in_its_group_keeps_it(self):
        self.esbuild(7171, pgid=7098)
        self.rows[7098] = (1, 7098, 10, OLD, "/Users/x/.local/bin/claude --resume abc")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_young_one_is_kept(self):
        self.esbuild(7171, lstart=NEW)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_socket_keeps_it(self):
        self.esbuild(7171)
        self.socket_pids.add(7171)
        self.assertEqual(self.run_reap(), (0, 0))
        self.esbuild(7171)
        self.socket_pids.clear()
        self.ports[7171] = {5000}
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_child_keeps_it(self):
        self.esbuild(7171)
        self.rows[7200] = (7171, 7200, 10, OLD, "sleep 100")
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_primary_checkout_is_kept(self):
        self.esbuild(7171, where=Path("/repo/primary"))
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_a_claimed_worktree_is_kept(self):
        self.esbuild(7171)
        self.claims.add(WT)
        self.assertEqual(self.run_reap(), (0, 0))
        self.assertEqual(self.sent, [])

    def test_every_failed_probe_keeps_it(self):
        self.esbuild(7171)
        reaper.sockets.side_effect = lambda pid: None
        self.assertEqual(self.run_reap(), (0, 0))
        reaper.sockets.side_effect = lambda pid: False
        del self.cwds[7171]
        self.assertEqual(self.run_reap(), (0, 0))
        self.cwds[7171] = WT
        reaper.claimed.side_effect = lambda wt, j, t=900: True   # claimed() maps failure to True
        self.assertEqual(self.run_reap(), (0, 0))
        reaper.claimed.side_effect = self.fake_claimed
        reaper.processes.side_effect = lambda: None
        with self.assertRaises(RuntimeError):
            self.run_reap()
        self.assertEqual(self.sent, [])

    def test_a_socket_opened_by_the_recheck_keeps_it(self):
        self.esbuild(7171)
        calls = []

        def later(pid):
            calls.append(pid)
            return len(calls) > 1
        reaper.sockets.side_effect = later
        self.assertEqual(self.run_reap(), (0, 1))
        self.assertEqual(self.sent, [])

    def test_only_an_esbuild_service_binary_matches(self):
        for cmd in (ESBUILD,
                    "/x/node_modules/@esbuild/linux-x64/bin/esbuild --service",
                    "/x/node_modules/.bin/esbuild --service=0.19.2"):
            self.assertTrue(reaper.esbuild_service(cmd), cmd)
        for cmd in ("node /x/node_modules/.bin/esbuild --service=0.19.2",
                    "/x/node_modules/.bin/esbuild src/index.ts --bundle",
                    "/usr/local/bin/esbuild --service=0.19.2",
                    f"tmux new-session -d {ESBUILD}",
                    f"/Users/x/.local/bin/claude --bg run {ESBUILD}", ""):
            self.assertFalse(reaper.esbuild_service(cmd), cmd)


class SocketsTest(unittest.TestCase):
    def run_lsof(self, stdout, rc=0):
        with mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(returncode=rc, stdout=stdout)):
            return reaper.sockets(7171)

    def test_a_dead_stdio_socketpair_is_not_a_socket(self):
        files = "p7171\nfcwd\ntDIR\nn/wt\nf0\ntunix\nn->(none)\nf1\ntunix\nn->(none)\nf3\ntKQUEUE\nncount=0\n"
        self.assertFalse(self.run_lsof(files))
        self.assertTrue(self.run_lsof(files + "f4\ntunix\nn->0x8561a0dfe2fdb8fc\n"))
        self.assertTrue(self.run_lsof(files + "f4\ntunix\nn/tmp/x.sock\n"))
        self.assertTrue(self.run_lsof(files + "f4\ntIPv4\nn127.0.0.1:5000\n"))
        self.assertTrue(self.run_lsof(files + "f4\ntIPv6\nn*:5000\n"))

    def test_a_failed_probe_is_unknown(self):
        self.assertIsNone(self.run_lsof("", rc=1))
        self.assertIsNone(self.run_lsof("p9\nfcwd\ntDIR\nn/\n"))
        with mock.patch.object(reaper.subprocess, "run",
                               side_effect=reaper.subprocess.TimeoutExpired("lsof", 30)):
            self.assertIsNone(reaper.sockets(7171))


class ClaimsTest(unittest.TestCase):
    """The claim probe reads the janitor's --claims output; anything unexpected is a claim."""

    def probe(self, stdout, rc=0, own=None):
        result = mock.Mock(returncode=rc, stdout=stdout)
        env = {"CLAUDE_CODE_SESSION_ID": own} if own else {}
        with mock.patch.object(reaper.subprocess, "run", return_value=result), \
             mock.patch.dict(reaper.os.environ, env, clear=True):
            return reaper.claimed(WT, Path("/janitor"))

    def test_no_live_lines_is_unclaimed(self):
        self.assertFalse(self.probe("CLAIMS session_grace_hours=24\nRECENT\tharness=Claude\tid=a\tcwd=/wt\n"))

    def test_a_live_cwd_or_tool_line_is_a_claim(self):
        self.assertTrue(self.probe("CLAIMS x\nLIVE\tharness=Claude\tid=a\tcwd=/wt/docs-m9\n"))
        self.assertTrue(self.probe("CLAIMS x\nLIVE_TOOL\tharness=Codex\tid=b\tpath=/wt\tscope=x\n"))

    def test_own_session_mentions_do_not_count(self):
        self.assertFalse(self.probe("CLAIMS x\nLIVE_TOOL\tharness=Claude\tid=me\tpath=/wt\tscope=x\n", own="me"))
        self.assertTrue(self.probe("CLAIMS x\nLIVE_TOOL\tharness=Claude\tid=mex\tpath=/wt\tscope=x\n", own="me"))

    def test_a_timeout_is_a_claim(self):
        with mock.patch.object(reaper.subprocess, "run",
                               side_effect=reaper.subprocess.TimeoutExpired("janitor", 900)):
            self.assertTrue(reaper.claimed(WT, Path("/janitor")))

    def test_failure_or_garbage_is_a_claim(self):
        self.assertTrue(self.probe("", rc=2))
        self.assertTrue(self.probe("ERROR\tharness=Claude\n"))


class PatternTest(unittest.TestCase):
    def test_launchers_and_their_ports(self):
        for cmd, port in (("npm run preview --port 8811 --ip 0.0.0.0", 8811),
                          ("npm run dev -- --port 3000", 3000),
                          ("node node_modules/.bin/next dev --webpack --port 4462", 4462),
                          ("/opt/homebrew/bin/node /x/node_modules/.bin/wrangler dev --port=8787", 8787),
                          ("node /x/node_modules/wrangler/bin/wrangler.js pages dev -p 8788", 8788),
                          ("node /x/node_modules/.bin/vite --port 5173", 5173),
                          ("npm run dev", 0), ("node ./node_modules/.bin/next start --port x", 0),
                          ("node ./node_modules/.bin/react-scripts start", reaper.ANY_PORT)):
            self.assertEqual(reaper.launcher(cmd), port, cmd)

    def test_not_launchers(self):
        for cmd in ("npm run build", "npm run test --port 1", "/bin/bash sup.sh --port 8811",
                    "node ./node_modules/.bin/react-scripts build",
                    "tmux new-session -d npm run dev --port 5173",
                    "SCREEN -dmS x npm run dev --port 5173",
                    "/Users/x/.local/bin/claude --bg run npm run dev --port 3000",
                    "sh -c npm run dev --port 3000", "node", ""):
            self.assertIsNone(reaper.launcher(cmd), cmd)


class WorktreeTest(unittest.TestCase):
    """Real git: a primary checkout, a linked worktree, and a subdirectory of each."""

    def test_only_a_linked_worktree_is_one(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            primary, linked = base / "repo", base / "wt"

            def git(*args):
                subprocess.run(["git", "-C", str(primary), *args], check=True, capture_output=True)
            primary.mkdir()
            git("init", "-q")
            (primary / "web" / "next").mkdir(parents=True)
            (primary / "web" / "next" / "f").write_text("x")
            git("add", ".")
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
            git("worktree", "add", "-q", str(linked))
            self.assertIsNone(reaper.linked_worktree(primary))
            self.assertIsNone(reaper.linked_worktree(primary / "web" / "next"))
            self.assertEqual(reaper.linked_worktree(linked), linked)
            self.assertEqual(reaper.linked_worktree(linked / "web" / "next"), linked)
            self.assertIsNone(reaper.linked_worktree(base))


class ServedPortsTest(unittest.TestCase):
    def run_status(self, stdout, rc=0, which="/bin/tailscale"):
        with mock.patch.object(reaper.shutil, "which", return_value=which), \
             mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(returncode=rc, stdout=stdout)):
            return reaper.served_ports()

    def test_proxies_are_read_and_tcp_listen_ports_are_not(self):
        status = {"TCP": {"8157": {"HTTP": True}, "9000": {"TCPForward": "127.0.0.1:3000"}},
                  "Web": {"h:8157": {"Handlers": {
                      "/": {"Proxy": "http://127.0.0.1:3157"}, "/v": {"Proxy": "http://127.0.0.1:4979/"}}}}}
        self.assertEqual(self.run_status(json.dumps(status)), {3157, 4979, 3000})

    def test_no_tailscale_is_nothing_served_and_a_failure_is_unknown(self):
        with mock.patch.object(reaper.os, "access", return_value=False):
            self.assertEqual(self.run_status("", which=None), set())
        self.assertIsNone(self.run_status("not json"))


class PressureTest(unittest.TestCase):
    def run_sysctl(self, level, swap):
        answers = {"kern.memorystatus_vm_pressure_level": level, "vm.swapusage": swap}

        def fake(args, **kw):
            value = answers[args[-1]]
            if value is None:
                raise reaper.subprocess.CalledProcessError(1, args)
            return mock.Mock(stdout=value + "\n")
        with mock.patch.object(reaper.subprocess, "run", side_effect=fake):
            return reaper.pressure(log="/nonexistent/pressure.log")

    def test_only_the_pressure_level_counts(self):
        tight = "total = 14336.00M  used = 13432.75M  free = 903.25M  (encrypted)"
        self.assertEqual(self.run_sysctl("1", tight), (False, ""))
        self.assertEqual(self.run_sysctl("2", tight), (True, "memory pressure level 2"))
        self.assertEqual(self.run_sysctl("4", tight), (True, "memory pressure level 4"))

    def test_a_failed_probe_is_not_pressure(self):
        self.assertEqual(self.run_sysctl(None, None), (False, ""))

    def run_log(self, level, text, now):
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as f:
            f.write(text)
        self.addCleanup(os.unlink, f.name)
        with mock.patch.object(reaper.subprocess, "run",
                               return_value=mock.Mock(stdout=level + "\n")):
            return reaper.pressure(log=f.name, now=now)

    def test_a_level_two_sample_in_the_last_hour_counts(self):
        now = calendar.timegm((2026, 10, 5, 7, 0, 0))
        log = ("2026-10-04T17:32:44Z load=1 swap=1M cmpGB=9.2\n"
               "2026-10-05T06:10:00Z load=1 swap=1M mp=2 cmpGB=9\n"
               "2026-10-05T06:30:00Z load=1 swap=1M mp=2 cmpGB=9\n"
               "2026-10-05T06:55:00Z load=1 swap=1M mp=1 cmpGB=9\n")
        self.assertEqual(self.run_log("1", log, now),
                         (True, "memory pressure level 2 at 2026-10-05T06:30:00Z"))
        self.assertEqual(self.run_log("1", log, now + 1801), (False, ""))
        self.assertEqual(self.run_log("1", log.replace("mp=2", "mp=1"), now), (False, ""))
        self.assertEqual(self.run_log("1", "", now), (False, ""))
        with mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(stdout="1\n")):
            self.assertEqual(reaper.pressure(log="/nonexistent/pressure.log", now=now), (False, ""))

    def test_no_log_is_configured_by_default(self):
        # The sampler is host-specific (stima-watch on one machine); unset, only the live
        # level is read, and a log path is never guessed.
        self.assertEqual(reaper.PRESSURE_LOG, os.environ.get("CC_DEV_SERVER_PRESSURE_LOG", ""))
        with mock.patch.object(reaper, "PRESSURE_LOG", ""), \
             mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(stdout="1\n")), \
             mock.patch("builtins.open", side_effect=AssertionError("opened a log")):
            self.assertEqual(reaper.pressure(), (False, ""))


class ConnectedTest(unittest.TestCase):
    def test_both_ends_count_and_empty_is_a_failed_probe(self):
        result = mock.Mock(returncode=0, stdout="p1\nn127.0.0.1:55001->127.0.0.1:3633\nn[::1]:3579->[::1]:61000\n")
        with mock.patch.object(reaper.subprocess, "run", return_value=result):
            self.assertEqual(reaper.connected(), {55001, 3633, 3579, 61000})
        with mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(reaper.connected())


class ConnectionsTest(unittest.TestCase):
    """The per-process view the age bound of the orphan reaper judges a dev server's use by."""

    LISTING = ("p10\nn127.0.0.1:50000->127.0.0.1:8788\nn[::1]:50001->[::1]:8788\n"
               "p11\nn127.0.0.1:8788->127.0.0.1:50000\np12\nn100.80.0.9:8788->100.64.0.2:51000\n")

    def test_every_connection_is_listed_with_its_process_and_both_ends(self):
        with mock.patch.object(reaper.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=self.LISTING)) as run:
            found = reaper.connections()
        self.assertEqual(found, [(10, "127.0.0.1:50000", "127.0.0.1:8788"), (10, "[::1]:50001", "[::1]:8788"),
                                 (11, "127.0.0.1:8788", "127.0.0.1:50000"), (12, "100.80.0.9:8788", "100.64.0.2:51000")])
        self.assertIn("-Fpn", run.call_args.args[0])
        self.assertIn("-sTCP:ESTABLISHED", run.call_args.args[0])

    def test_a_failed_or_empty_probe_is_none_never_no_connections(self):
        for result in (mock.Mock(returncode=1, stdout=""), mock.Mock(returncode=0, stdout=""), mock.Mock(returncode=2, stdout="p1\n")):
            with mock.patch.object(reaper.subprocess, "run", return_value=result):
                self.assertIsNone(reaper.connections())
        with mock.patch.object(reaper.subprocess, "run", side_effect=OSError):
            self.assertIsNone(reaper.connections())

    def test_loopback_between_the_trees_own_processes_is_not_outside(self):
        conns = [(10, "127.0.0.1:50000", "127.0.0.1:8788"), (11, "127.0.0.1:8788", "127.0.0.1:50000")]
        self.assertIsNone(reaper.outside_client(conns, [10, 11], {8788}))

    def test_a_process_outside_the_tree_connected_to_a_listened_port_is_outside(self):
        conns = [(99, "127.0.0.1:50000", "127.0.0.1:8788")]
        self.assertEqual(reaper.outside_client(conns, [10, 11], {8788}), (99, "127.0.0.1:50000", "127.0.0.1:8788"))
        self.assertIsNone(reaper.outside_client(conns, [10, 11], {9999}))

    def test_a_peer_on_another_host_shows_only_the_servers_end_and_is_outside(self):
        conns = [(11, "100.80.0.9:8788", "100.64.0.2:51000")]
        self.assertEqual(reaper.outside_client(conns, [10, 11], {8788}), conns[0])

    def test_the_trees_own_client_of_another_listener_in_the_tree_is_internal(self):
        conns = [(10, "127.0.0.1:50000", "127.0.0.1:63069"), (11, "127.0.0.1:63069", "127.0.0.1:50000")]
        self.assertIsNone(reaper.outside_client(conns, [10, 11], {63069}))

    def test_a_connection_of_the_tree_to_a_port_it_does_not_listen_on_is_not_use(self):
        self.assertIsNone(reaper.outside_client([(10, "127.0.0.1:50000", "127.0.0.1:443")], [10], {8788}))


class ListeningTest(unittest.TestCase):
    def test_an_empty_listing_is_a_failed_probe(self):
        result = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(reaper.subprocess, "run", return_value=result):
            self.assertIsNone(reaper.listening())

    def test_listeners_parse_every_address_form(self):
        result = mock.Mock(returncode=0, stdout="p10\nn*:8811\nn[::1]:9229\np11\nn127.0.0.1:4462\n")
        with mock.patch.object(reaper.subprocess, "run", return_value=result):
            self.assertEqual(reaper.listening(), {10: {8811, 9229}, 11: {4462}})


if __name__ == "__main__":
    unittest.main()
