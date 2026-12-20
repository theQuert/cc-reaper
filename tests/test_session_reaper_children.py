#!/usr/bin/env python3
"""stima-api#14084: a closed session's background commands end with it.

1. A close ends the session's descendants still alive after claude exited: TERM, then KILL after CHILD_TERM_WAIT, each by
   pid and start time; one that ended by itself is not counted: `children-ended=1`.
2. A pid of the snapshot that now belongs to another process (same pid, new start) is not touched; a never-kill pid is not.
3. Report-only: the row carries `children=<n>` and nothing is signalled.
4. A kept session never reaches reap(), so its descendants are never listed for ending (main loop: `if not keep and apply`).
Run: python3 tests/test_session_reaper_children.py"""

import importlib.util
import signal
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "shell" / "session-reaper.py"
spec = importlib.util.spec_from_file_location("session_reaper_14084", SOURCE)
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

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
