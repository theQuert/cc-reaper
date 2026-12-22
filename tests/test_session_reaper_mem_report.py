#!/usr/bin/env python3
"""stima-api#14336: a long-lived session grows (31 days: 3,763 MB, 2,539 MB of it compressed) and the memory lands in
swap. The reaper lists, in its report, every live foreground session at or above MEM_REPORT_MIN_MB, largest first, with
the footprint `ps` rss leaves out. It is a list: it closes nothing and restarts nothing, and a person restarts one with
`claude --resume`. An earlier design that restarted sessions from the old launch flags was cut after a security review;
the last class here fails if any of it comes back.

Every test uses fakes: the footprint reader never calls the real tool, and nothing here reads a tmux or a process.
Run: python3 -I -B tests/test_session_reaper_mem_report.py
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reaper = load("session_reaper_mem_report", ROOT / "shell" / "session-reaper.py")
SID = "11111111-aaaa-bbbb-cccc-222222222222"
# What `/usr/bin/footprint -f bytes --noCategories -p <pid>` printed for a claude pid on this host (2026-12-22).
SAMPLE = """======================================================================
claude [81576]: 64-bit    Footprint: 2988052488 B (16384 bytes per page)
======================================================================

Auxiliary data:
    phys_footprint: 2988085256 B
    phys_footprint_peak: 3477229576 B
"""


def session(tmux, pid, sid_char="1", **kw):
    s = {"kind": "interactive", "tmux": tmux, "name": tmux, "sid": sid_char * 8 + SID[8:], "pid": pid, "start": "t0",
         "pane": "%9", "cwd": "/w", "status": "idle", "status_at": 1, "idle_min": 45, "claims": [], "owned": [],
         "last_text": "x", "fg": True, "descendants": 0, "file": "/x/s.json"}
    return dict(s, **kw)


def sizes(table):
    return lambda pid: table.get(pid)


CFG = dict(reaper.DEFAULTS)


class Footprint(unittest.TestCase):
    def read(self, rc, out, pid=81576):
        calls = []

        def runner(cmd, timeout=30):
            calls.append(cmd)
            return rc, out
        return reaper.footprint_mb(pid, runner), calls

    def test_the_output_this_host_prints_is_read_in_mb_with_compressed_pages_in_it(self):
        mb, calls = self.read(0, SAMPLE)
        self.assertAlmostEqual(mb, 2988052488 / (1 << 20))
        self.assertEqual(calls[0][0], "/usr/bin/footprint")
        self.assertEqual(calls[0][-2:], ["-p", "81576"])

    def test_the_unit_forms_footprint_can_print(self):
        for text, want in (("Footprint: 3009 MB (16384", 3009.0), ("Footprint: 2 GB (16384", 2048.0),
                           ("Footprint: 512 KB (16384", 0.5), ("Footprint: 1048576 B (16384", 1.0)):
            with self.subTest(text):
                self.assertAlmostEqual(self.read(0, f"claude [81576]: 64-bit    {text} bytes per page)\n")[0], want)

    def test_garbage_a_failed_run_another_pid_or_zero_is_none(self):
        self.assertIsNone(self.read(0, "")[0])
        self.assertIsNone(self.read(0, "no footprint here\n")[0])
        self.assertIsNone(self.read(66, SAMPLE)[0])
        self.assertIsNone(self.read(0, SAMPLE, pid=1)[0])
        self.assertIsNone(self.read(0, "claude [81576]: 64-bit    Footprint: 0 B (16384 bytes per page)\n")[0])
        self.assertIsNone(self.read(0, "claude [81576]: 64-bit    Footprint: abc MB\n")[0])


class OneRead(unittest.TestCase):
    def test_one_read_is_given_three_seconds(self):
        given = []

        def runner(cmd, timeout=30):
            given.append(timeout)
            return 0, SAMPLE
        self.assertIsNotNone(reaper.footprint_mb(81576, runner))
        self.assertEqual(given, [3])


class Listing(unittest.TestCase):
    def test_sessions_at_and_above_the_floor_come_largest_first_and_one_below_is_left_out(self):
        gathered = [session("a", 1), session("b", 2), session("c", 3), session("d", 4)]
        found, floor, _ = reaper.mem_report(gathered, CFG, sizes({1: 2500.0, 2: 3500.0, 3: 2048.0, 4: 2047.9}))
        self.assertEqual([(mb, s["tmux"]) for mb, s in found], [(3500.0, "b"), (2500.0, "a"), (2048.0, "c")])
        self.assertEqual(floor, 2048.0)

    def test_the_floor_is_a_key(self):
        gathered = [session("a", 1), session("b", 2)]
        found, floor, _ = reaper.mem_report(gathered, dict(CFG, MEM_REPORT_MIN_MB="500"), sizes({1: 600.0, 2: 400.0}))
        self.assertEqual(([s["tmux"] for _, s in found], floor), (["a"], 500.0))

    def test_an_unreadable_footprint_is_skipped_without_an_exception(self):
        gathered = [session("a", 1), session("b", 2)]
        found, _, _ = reaper.mem_report(gathered, CFG, sizes({1: None, 2: 3000.0}))
        self.assertEqual([s["tmux"] for _, s in found], ["b"])

    def test_floor_zero_never_runs_the_footprint_tool(self):
        def never(pid):
            raise AssertionError("the footprint tool was run")
        self.assertEqual(reaper.mem_report([session("a", 1)], dict(CFG, MEM_REPORT_MIN_MB="0"), never), ([], 0.0, 0))
        with mock.patch.object(reaper, "run", side_effect=AssertionError("a command was run")):
            self.assertEqual(reaper.mem_report([session("a", 1)], dict(CFG, MEM_REPORT_MIN_MB="0")), ([], 0.0, 0))

    def test_any_keep_reason_busy_or_protected_is_still_listed_a_list_is_not_a_close(self):
        gathered = [session("keep-me", 1, status="busy"), session("uiux-1", 2, claims=[("o/r", "7")]),
                    session("idle", 3, idle_min=2)]
        found, _, _ = reaper.mem_report(gathered, dict(CFG, PROTECT="keep-*"), sizes({1: 3000.0, 2: 3100.0, 3: 3200.0}))
        self.assertEqual([s["tmux"] for _, s in found], ["idle", "uiux-1", "keep-me"])

    def test_only_a_live_foreground_interactive_session_is_read(self):
        asked = []

        def reader(pid):
            asked.append(pid)
            return 3000.0
        gathered = [session("bg", 1, kind="bg"), session("detached", 2, unattached=True), session("away", 3, fg=False),
                    session("ok", 4)]
        found, _, _ = reaper.mem_report(gathered, CFG, reader)
        self.assertEqual(([s["tmux"] for _, s in found], asked), (["ok"], [4]))

    def test_the_section_lines(self):
        found = [(3500.0, session("b", 2, "2", idle_min=45.4)), (2500.4, session("a", 1))]
        self.assertEqual(reaper.mem_lines(found, 2048.0, 0), [
            "- b (22222222-aaaa-bbbb-cccc-222222222222): 3500 MB, idle 45 min", "- a (11111111-aaaa-bbbb-cccc-222222222222): 2500 MB, idle 45 min",
            "2 sessions at or above 2048 MB, 6000 MB in all; a person restarts one with: claude --resume <session id>"])
        self.assertEqual(reaper.mem_lines([], 2048.0, 0), ["no session at or above 2048 MB"])
        self.assertEqual(reaper.mem_lines([], 2048.0, 2), [
            "no session at or above 2048 MB", "2 not read: the list's 20 s for this round were spent"])

    def test_the_reads_stop_at_the_time_limit_and_the_rest_are_counted_as_not_read(self):
        now = [0.0]

        def reader(pid):
            now[0] += 8.0
            return 3000.0
        gathered = [session(n, i) for i, n in enumerate("abcde", 1)]
        found, _, unread = reaper.mem_report(gathered, CFG, reader, clock=lambda: now[0], limit=20.0)
        self.assertEqual(([s["tmux"] for _, s in found], unread), (["a", "b", "c"], 2))

    def test_with_no_time_left_nothing_is_read_and_only_sessions_that_would_be_read_are_counted(self):
        def never(pid):
            raise AssertionError("the footprint tool was run")
        gathered = [session("a", 1), session("bg", 2, kind="bg")]
        self.assertEqual(reaper.mem_report(gathered, CFG, never, limit=0.0), ([], 2048.0, 1))


class Main(unittest.TestCase):
    """main() on a live config in a scratch HOME: the `## Memory` section, the stdout line and a failing step."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)

    def run_main(self, gathered, footprint, floor="2048", conf_floor=True):
        conf = self.d / "session-reaper.conf"
        conf.write_text(f"REPORT={self.d / 'report.md'}\nCC_NEVER_KILL_PIDS=\nREAPED_DIR={self.d / 'reaped'}\n"
                        f"CLOSED_LOG={self.d / 'closed.md'}\nSTATE_DIR={self.d / 'state'}\nDEAD_CLAIMS=off\nBARE_TMUX=off\n"
                        f"BG_STOP=off\nNEVER_CLOSE=\nPROTECT=\nSESSION_STATE=off\nDISPATCH_FILE=\nAPPLY=0\n"
                        + (f"MEM_REPORT_MIN_MB={floor}\n" if conf_floor else ""))
        out = io.StringIO()
        patches = [mock.patch.object(reaper, "CONFIG", conf), mock.patch.object(reaper, "gather", return_value=gathered),
                   mock.patch.object(reaper, "prefetch"), mock.patch.object(reaper, "recover_exiting", return_value=[]),
                   mock.patch.object(reaper, "decide", return_value=["idle:45<60min"]),
                   mock.patch.object(reaper, "confirm_close", side_effect=lambda s, cfg, keep: keep),
                   mock.patch.object(reaper, "footprint_mb", side_effect=footprint),
                   mock.patch.object(reaper, "reap", side_effect=AssertionError("a test run never reaps")),
                   mock.patch.object(reaper, "alert")]
        with contextlib.ExitStack() as es:
            for m in patches:
                es.enter_context(m)
            with contextlib.redirect_stdout(out):
                rc = reaper.main(["--config", str(conf)])
        return rc, (self.d / "report.md").read_text(), out.getvalue()

    def test_the_report_has_the_memory_section_largest_first_and_stdout_one_line(self):
        gathered = [session("a", 1, "1"), session("b", 2, "2"), session("small", 3, "3")]
        rc, report, out = self.run_main(gathered, sizes({1: 2500.0, 2: 3500.0, 3: 400.0}))
        self.assertEqual(rc, 0)
        section = report.split("## Memory\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual(section, ["- b (22222222-aaaa-bbbb-cccc-222222222222): 3500 MB, idle 45 min", "- a (11111111-aaaa-bbbb-cccc-222222222222): 2500 MB, idle 45 min",
                                   "2 sessions at or above 2048 MB, 6000 MB in all; a person restarts one with: "
                                   "claude --resume <session id>"])
        self.assertIn("session-reaper memory: 2 at or above 2048 MB, 6000 MB\n", out)

    def test_with_none_the_section_says_so(self):
        rc, report, out = self.run_main([session("a", 1)], sizes({1: 100.0}))
        self.assertIn("## Memory\nno session at or above 2048 MB\n", report)
        self.assertIn("session-reaper memory: 0 at or above 2048 MB, 0 MB\n", out)

    def test_the_default_floor_applies_without_a_key(self):
        rc, report, _ = self.run_main([session("a", 1)], sizes({1: 3000.0}), conf_floor=False)
        self.assertIn("- a (11111111-aaaa-bbbb-cccc-222222222222): 3000 MB", report)

    def test_a_round_past_its_budget_reads_no_footprint_and_says_how_many_it_left(self):
        def never(pid):
            raise AssertionError("the footprint tool was run")
        with mock.patch.object(reaper, "MEM_REPORT_SECONDS", 0.0):
            rc, report, out = self.run_main([session("a", 1), session("b", 2, "2")], never)
        self.assertEqual(rc, 0)
        self.assertIn("## Memory\nno session at or above 2048 MB\n2 not read: the list's 0 s for this round were spent\n",
                      report)
        self.assertIn("session-reaper memory: 0 at or above 2048 MB, 0 MB, 2 not read\n", out)

    def test_the_list_never_takes_more_than_the_round_has_left(self):
        limits = []

        def spy(gathered, cfg, footprint=None, clock=None, limit=None):
            limits.append(limit)
            return [], 2048.0, 0
        with mock.patch.object(reaper, "mem_report", side_effect=spy), \
                mock.patch.object(reaper, "budget_left", return_value=7.5):
            self.run_main([session("a", 1)], sizes({1: 3000.0}))
        self.assertEqual(limits, [7.5])

    def test_floor_zero_has_no_section_no_line_and_never_runs_the_tool(self):
        def never(pid):
            raise AssertionError("the footprint tool was run")
        rc, report, out = self.run_main([session("a", 1)], never, floor="0")
        self.assertEqual(rc, 0)
        self.assertNotIn("## Memory", report)
        self.assertNotIn("session-reaper memory", out)

    def test_a_footprint_reader_that_raises_leaves_the_rest_of_the_round_intact(self):
        def boom(pid):
            raise RuntimeError("SECRET-DETAIL")
        rc, report, out = self.run_main([session("a", 1)], boom)
        self.assertEqual(rc, 0)
        self.assertIn("## Close paths", report)
        self.assertIn("| a |", report)  # the session's own row
        self.assertIn("- memory report: RuntimeError\n", report)
        self.assertNotIn("SECRET-DETAIL", report + out)
        self.assertNotIn("## Memory", report)
        self.assertIn("session-reaper paths:", out)

    def test_the_round_closes_nothing_and_starts_nothing(self):
        with mock.patch.object(reaper, "run", wraps=reaper.run) as run:  # footprint_mb is patched out: no command at all
            self.run_main([session("a", 1)], sizes({1: 3000.0}))
        self.assertEqual([c.args[0][0] for c in run.call_args_list if c.args[0][0] in ("tmux", "claude")], [])


class NothingRestarts(unittest.TestCase):
    """The reaper lists memory and never restarts a session: a security review cut the restart (stima-api#14336)."""

    def test_the_restart_code_is_gone(self):
        for name in ("mem_recycle", "mem_recycle_round", "mem_recycle_candidates", "launch_args", "proc_argv",
                     "argv_permission_mode", "settings_default_mode", "mem_permission_block", "mem_restart_up",
                     "mem_state_read", "mem_state_write", "mem_recycled_notes", "MEM_RECYCLE_SOFT", "LAUNCH_DROP",
                     "SETTINGS"):
            with self.subTest(name):
                self.assertFalse(hasattr(reaper, name))

    def test_no_recycle_key_or_path_remains(self):
        for key in ("MEM_RECYCLE", "MEM_RECYCLE_MIN_MB", "MEM_RECYCLE_IDLE_MINUTES", "MEM_RECYCLE_MAX"):
            self.assertNotIn(key, reaper.DEFAULTS)
        self.assertNotIn("MEM_RECYCLE", reaper.PR_ONLY_SOURCES)
        self.assertNotIn("recycle", reaper.reap.__code__.co_varnames)
        self.assertEqual(reaper.DEFAULTS["MEM_REPORT_MIN_MB"], "2048")
        self.assertNotIn("MEM_RECYCLE", reaper.path_rows(CFG, True, [], [], 0, [], 0))

    def test_the_source_never_starts_claude_or_a_tmux_session(self):
        text = (ROOT / "shell" / "session-reaper.py").read_text()
        self.assertNotIn('"new-session"', text)
        self.assertNotIn("--resume", text.split("# ---------- memory report")[1].split("# ---------- close paths")[0]
                         .replace("claude --resume <session id>", ""))


if __name__ == "__main__":
    unittest.main()
