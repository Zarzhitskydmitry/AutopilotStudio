import cProfile
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from autopilot_studio._diagnostics import (
    ScriptDebugger,
    diagnostic_options,
    preview_value,
    profile_report,
)
from autopilot_studio.contracts import InstanceState, ProjectId, RunError
from autopilot_studio.runtime import RunManager, RunSpec


class DiagnosticTests(unittest.TestCase):
    @unittest.skipUnless(
        os.name == "nt" and os.getenv("RUN01_LIVE") == "1", "requires Windows workers"
    )
    def test_manager_debug_stop_and_profile_contract(self):
        with TemporaryDirectory() as folder, RunManager() as manager:
            path = Path(folder) / "fixture.py"
            path.write_text("value = 7\nprint(value)\n", encoding="utf-8")
            project = ProjectId(uuid4())

            def start(mode, lines=()):
                operation = manager.start(
                    RunSpec(
                        project,
                        path,
                        trusted=True,
                        capture_output=True,
                        diagnostic=mode,
                        breakpoints=lines,
                    )
                )
                status = manager.wait_operation(operation, timeout=8)
                self.assertIsNone(status.error)
                return status.instance_id

            def wait_state(instance, state):
                deadline = time.monotonic() + 8
                while manager.info(instance).status.state != state:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)

            debug = start("debug", (1,))
            wait_state(debug, InstanceState.PAUSED)
            self.assertTrue(manager.diagnostics(debug)["waiting"])
            manager.resume(debug, step="into")
            wait_state(debug, InstanceState.PAUSED)
            self.assertEqual(manager.diagnostics(debug)["frames"][0]["line"], 2)
            stopped = manager.wait_operation(manager.stop(debug), timeout=8)
            self.assertIsNone(stopped.error)
            self.assertFalse(manager.diagnostics(debug)["waiting"])
            self.assertFalse(any(entry.kind == "output" for entry in manager.journal(debug)))
            with self.assertRaises(RunError):
                manager.resume(debug, step="over")
            profile = start("profile")
            wait_state(profile, InstanceState.STOPPED)
            self.assertTrue(manager.diagnostics(profile)["functions"])
            self.assertFalse(any(entry.kind == "output" for entry in manager.journal(profile)))

    def test_preview_avoids_user_code_and_masks_secrets(self):
        class Unsafe:
            def __repr__(self):
                raise AssertionError("repr must not run")

        self.assertEqual(preview_value("count", 12), "12")
        for name, value in (("API_TOKEN", 12), ("text", "fixture"), ("obj", Unsafe())):
            self.assertEqual(preview_value(name, value), "•••")
        for value in (12, True, None, 2.5):
            self.assertEqual(preview_value("alias", value, frozenset({str(value)})), "•••")
        self.assertEqual(preview_value("huge", 1 << 65), "•••")
        self.assertEqual(preview_value("nonfinite", float("inf")), "•••")

    def test_options_are_bounded(self):
        self.assertEqual(diagnostic_options("debug", [3, 3, 5]), ("debug", (3, 5)))
        for mode, lines in (
            ("bad", []),
            ("debug", [True]),
            ("profile", [2]),
            ("debug", [0]),
            (None, []),
            ("debug", None),
            ("debug", list(range(257))),
        ):
            with self.assertRaises(RunError):
                diagnostic_options(mode, lines)

    def test_trace_and_failure_snapshot_use_only_script_frames(self):
        source = compile(
            "def f():\n    count = 4\n    return count\n"
            "total = f()\nraise RuntimeError('fixture-secret')\n",
            "fixture.py",
            "exec",
        )
        stops = []
        commands = iter(("into", "over", "out", "continue"))

        def pause(snapshot):
            stops.append(snapshot["frames"])
            return {"step": next(commands)}

        debugger = ScriptDebugger("fixture.py", (4,), (), pause)
        try:
            debugger.run(lambda: exec(source, {}))
        except RuntimeError as error:
            failure = debugger.failure(error.__traceback__)
        else:
            self.fail("Expected the fixture to raise")
        self.assertEqual([frames[0]["line"] for frames in stops], [4, 2, 3, 5])
        self.assertEqual(len(stops[1]), 2)
        self.assertIn({"name": "count", "value": "4"}, stops[2][0]["variables"])
        self.assertEqual(len(failure["frames"]), 1)
        self.assertNotIn("fixture-secret", repr(failure))

    def test_profile_report_filters_files_and_bounds_rows(self):
        names = [f"f{index}" for index in range(130)]
        source = compile(
            "\n".join(f"def {name}(): pass\n{name}()" for name in names), "fixture.py", "exec"
        )
        profile = cProfile.Profile()
        profile.runcall(exec, source, {})
        self.assertEqual(len(profile_report(profile, "fixture.py", ())["functions"]), 128)
        self.assertEqual(profile_report(profile, "other.py", ())["functions"], [])

    def test_trace_filters_events_and_preserves_step_depth(self):
        source = compile("pass", "fixture.py", "exec")
        foreign = SimpleNamespace(
            f_code=compile("pass", "foreign.py", "exec"),
            f_back=None,
        )
        outer = SimpleNamespace(f_code=source, f_lineno=4, f_locals={}, f_back=foreign)
        inner = SimpleNamespace(f_code=source, f_lineno=8, f_locals={"count": 3}, f_back=outer)
        snapshots = []
        commands = iter(("over", "out", "invalid"))

        def pause(snapshot):
            snapshots.append(snapshot)
            return {"step": next(commands)}

        debugger = ScriptDebugger("fixture.py", (4,), (), pause)
        self.assertIsNone(debugger.trace(foreign, "call", None))
        self.assertEqual(debugger.trace(outer, "call", None), debugger.trace)
        debugger.trace(inner, "line", None)
        debugger.trace(outer, "line", None)
        debugger.trace(inner, "line", None)
        outer.f_lineno = 5
        debugger.trace(outer, "line", None)
        debugger.trace(inner, "line", None)
        self.assertEqual(len(snapshots), 2)
        debugger.depth = 2
        debugger.trace(outer, "line", None)
        self.assertEqual(debugger.step, "continue")
        self.assertEqual(len(snapshots), 3)

    def test_failure_retains_the_innermost_sixteen_frames(self):
        source = compile(
            "def f(n):\n    if n: return f(n-1)\n    raise ValueError()\nf(25)",
            "fixture.py",
            "exec",
        )
        debugger = ScriptDebugger("fixture.py", (), (), lambda _: {})
        try:
            exec(source, {})
        except ValueError as error:
            frames = debugger.failure(error.__traceback__)["frames"]
        else:
            self.fail("Expected an exception")
        self.assertEqual(len(frames), 16)
        self.assertEqual(frames[0]["line"], 3)
