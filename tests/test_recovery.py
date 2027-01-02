import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio import _script_worker, ipc
from autopilot_studio.api import ErrorCode, ErrorPolicy, RecoveryStep, RunError, run_steps
from autopilot_studio.contracts import InstanceState, OperationError, ProjectId
from autopilot_studio.dispatcher import _dispatch
from autopilot_studio.projects import Project
from autopilot_studio.runtime import RunManager, RunSpec


class RecoveryTests(unittest.TestCase):
    def test_stop_and_retry_limit(self):
        attempts = []

        def fail(context):
            attempts.append(context.state.copy())
            context.state["partial"] = True
            raise ValueError("fixture failure")

        with self.assertRaisesRegex(ValueError, "fixture failure"):
            run_steps([RecoveryStep(fail)])
        self.assertEqual(attempts, [{}])
        attempts.clear()
        with self.assertRaisesRegex(ValueError, "fixture failure"):
            run_steps([RecoveryStep(fail, ErrorPolicy.RETRY, replay_safe=True)], max_recoveries=2)
        self.assertEqual(attempts, [{}, {}, {}])

    def test_skip_fallback_and_custom_from_clean_state(self):
        def fail(context):
            context.state["partial"] = True
            raise ValueError("fixture failure")

        def fallback(context):
            self.assertNotIn("partial", context.state)
            context.state["fallback"] = True

        def custom(context, error):
            self.assertIsInstance(error, ValueError)
            return ErrorPolicy.FALLBACK

        self.assertEqual(
            run_steps(
                [
                    RecoveryStep(fail, ErrorPolicy.SKIP, checkpoint=True),
                    RecoveryStep(fail, ErrorPolicy.FALLBACK, replay_safe=True, fallback=fallback),
                    RecoveryStep(
                        fail, ErrorPolicy.CUSTOM, replay_safe=True, fallback=fallback, custom=custom
                    ),
                ]
            ),
            {"fallback": True},
        )
        for invalid in (ErrorPolicy.CUSTOM, "retry"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "concrete"):
                run_steps([RecoveryStep(fail, ErrorPolicy.CUSTOM, custom=lambda _, error: invalid)])

    def test_restart_restores_nested_checkpoint_without_replaying_completed_prefix(self):
        attempts = []

        def prefix(context):
            attempts.append("prefix")
            context.state["values"] = [1]

        def modify(context):
            attempts.append("modify")
            context.state["values"].append(2)

        def recover(context):
            attempts.append("recover")
            self.assertEqual(context.state["values"], [1, 2])
            if attempts.count("recover") == 1:
                context.state["values"].append(99)
                raise ValueError("fixture failure")

        value = run_steps(
            [
                RecoveryStep(prefix, checkpoint=True),
                RecoveryStep(modify, replay_safe=True),
                RecoveryStep(recover, ErrorPolicy.RESTART, replay_safe=True),
            ]
        )
        self.assertEqual(value, {"values": [1, 2]})
        self.assertEqual(attempts, ["prefix", "modify", "recover", "modify", "recover"])

    def test_partial_effect_is_never_repeated_without_positive_verification(self):
        for policy in (
            ErrorPolicy.RETRY,
            ErrorPolicy.RESTART,
            ErrorPolicy.FALLBACK,
            ErrorPolicy.CUSTOM,
        ):
            for verifier in (None, lambda _: False, lambda _: 1):
                with self.subTest(policy=policy, verifier=verifier):
                    effects = []

                    def partial(context):
                        effects.append("synthetic effect")
                        raise OSError("reply lost")

                    with self.assertRaises(RunError) as error:
                        run_steps(
                            [
                                RecoveryStep(
                                    partial,
                                    policy,
                                    verify_repeat=verifier,
                                    fallback=partial,
                                    custom=lambda *_: ErrorPolicy.RETRY,
                                )
                            ]
                        )
                    self.assertIs(error.exception.code, ErrorCode.ACCESS_DENIED)
                    self.assertEqual(effects, ["synthetic effect"])

    def test_verified_retry_and_cancellation_during_check(self):
        attempts = []

        def action(context):
            attempts.append("action")
            if len(attempts) == 1:
                raise OSError("before external commit")

        def verify(context):
            attempts.append("verified absent")
            return True

        step = RecoveryStep(action, ErrorPolicy.RETRY, verify_repeat=verify)
        self.assertEqual(run_steps([step]), {})
        self.assertEqual(attempts, ["action", "verified absent", "action"])
        cancelled = Event()
        attempts.clear()

        def cancel_check(context):
            cancelled.set()
            return True

        with self.assertRaises(RunError) as error:
            run_steps(
                [RecoveryStep(action, ErrorPolicy.RETRY, verify_repeat=cancel_check)],
                cancel=cancelled,
            )
        self.assertIs(error.exception.code, ErrorCode.CANCELLED)
        self.assertEqual(attempts, ["action"])

    def test_deadlines_and_cancellation_take_precedence(self):
        def delay(context):
            context.sleep(30)

        def cancel(context):
            raise RunError(ErrorCode.CANCELLED, "explicit stop")

        for steps, timeout, expected in (
            ([RecoveryStep(delay, timeout=0.02)], 5, ErrorCode.EXECUTION_TIMEOUT),
            ([RecoveryStep(delay, ErrorPolicy.SKIP)], 0.02, ErrorCode.EXECUTION_TIMEOUT),
            ([RecoveryStep(cancel, ErrorPolicy.SKIP)], 5, ErrorCode.CANCELLED),
        ):
            with self.subTest(expected=expected), self.assertRaises(RunError) as error:
                run_steps(steps, timeout=timeout)
            self.assertIs(error.exception.code, expected)
        with self.assertRaises(ValueError):
            run_steps([], max_recoveries=-1)
        for kwargs in (
            {"timeout": 0},
            {"policy": "skip"},
            {"replay_safe": 1},
            {"policy": ErrorPolicy.FALLBACK},
            {"policy": ErrorPolicy.CUSTOM},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                RecoveryStep(delay, **kwargs)

    def test_worker_pause_cancellation_uses_pending_request_and_cleans_up(self):
        for connection_lost in (False, True):
            with self.subTest(connection_lost=connection_lost):
                cancelled = Event()
                commands = []

                def send(message):
                    commands.append(message)
                    if message.name == "recovery.cancel-pause":
                        if connection_lost:
                            raise OSError("pipe closed")
                        _script_worker._responses[message.request_id] = ipc.Failure(
                            message.request_id, OperationError(ErrorCode.CANCELLED, "fixture")
                        )

                with (
                    patch.object(_script_worker, "checkpoint"),
                    patch.object(_script_worker, "_send", side_effect=send),
                    patch.object(
                        _script_worker._condition, "wait", side_effect=lambda _: cancelled.set()
                    ),
                    self.assertRaises(RunError) as error,
                ):
                    _script_worker.request("recovery.pause", {"timeout": 1}, pause_cancel=cancelled)
                self.assertIs(error.exception.code, ErrorCode.CANCELLED)
                self.assertEqual(
                    [command.name for command in commands],
                    ["recovery.pause", "recovery.cancel-pause"],
                )
                self.assertEqual(commands[0].request_id, commands[1].request_id)
                self.assertNotIn(commands[0].request_id, _script_worker._responses)


@unittest.skipUnless(os.name == "nt", "requires Windows worker jobs")
class RecoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manager = self.enterContext(RunManager())

    def start(self, source, timeout=None):
        script = self.root / f"{uuid4()}.py"
        script.write_text(source, encoding="utf-8")
        launch = self.manager.start(
            RunSpec(
                ProjectId(uuid4()), script, trusted=True, capture_output=True, run_timeout=timeout
            )
        )
        result = self.manager.wait_operation(launch, timeout=8)
        self.assertIsNone(result.error)
        return result.instance_id

    def until(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail("Worker did not reach expected state")

    def state(self, instance):
        return self.manager.info(instance).status.state

    def output(self, instance):
        return [entry.text for entry in self.manager.journal(instance)]

    def test_paused_worker_resumes_and_stop_does_not_repeat(self):
        source = """
from autopilot_studio.api import ErrorPolicy, RecoveryStep, run_steps
attempted = False
def action(context):
    global attempted
    if not attempted:
        attempted = True
        raise ValueError('synthetic')
    print('resumed', flush=True)
run_steps([RecoveryStep(action, ErrorPolicy.PAUSE, replay_safe=True)])
"""
        resumed = self.start(source)
        self.until(lambda: self.state(resumed) is InstanceState.PAUSED)
        command = self.manager.resume(resumed)
        self.assertIsNone(self.manager.wait_operation(command, timeout=8).error)
        self.until(lambda: "resumed" in self.output(resumed))
        stopped = self.start(source)
        self.until(lambda: self.state(stopped) is InstanceState.PAUSED)
        command = self.manager.stop(stopped)
        self.assertIsNone(self.manager.wait_operation(command, timeout=8).error)
        self.assertNotIn("resumed", self.output(stopped))

    def test_pause_event_cancellation_and_timeout(self):
        for prefix, expected in (
            ("cancel = Event(); Timer(0.25, cancel.set).start()", "cancelled"),
            ("cancel = None", "execution_timeout"),
        ):
            with self.subTest(expected=expected):
                instance = self.start(f"""
from threading import Event, Timer
from autopilot_studio.api import ErrorPolicy, RecoveryStep, RunError, run_steps
from autopilot_studio._script_worker import request
try:
    request('recovery.pause', {{'timeout': False}})
except RunError as error:
    assert error.code == 'invalid_request'
else:
    raise AssertionError('Malformed pause accepted')
{prefix}
def action(context):
    raise ValueError('synthetic')
try:
    run_steps([RecoveryStep(action, ErrorPolicy.PAUSE, replay_safe=True)], timeout=1, cancel=cancel)
except RunError as error:
    print(error.code, flush=True)
""")
                self.until(lambda: expected in self.output(instance))

    def test_hard_watchdog_ends_blocked_action(self):
        project = Project.create(self.root / "project")
        profile = replace(dict(project.manifest.profiles)["default"], environment="system")
        project.write_manifest(replace(project.manifest, profiles=(("default", profile),)))
        project.save(
            "main.py",
            """
from time import sleep
from autopilot_studio.api import RecoveryStep, run_steps
def block(context):
    print('started', flush=True)
    sleep(60)
    print('late', flush=True)
run_steps([RecoveryStep(block, timeout=0.1)])
""",
        )
        accepted = _dispatch(
            self.manager,
            ipc.Request(
                uuid4(),
                "start_project",
                {
                    "root": str(project.root),
                    "profile": "default",
                    "trusted": True,
                    "capture_output": True,
                    "run_timeout": 3,
                },
            ),
        )
        self.assertIsInstance(accepted, ipc.Accepted)
        started = self.manager.wait_operation(accepted.operation_id, timeout=8)
        self.assertIsNone(started.error)
        instance = started.instance_id
        self.until(lambda: self.state(instance) is InstanceState.FAILED)
        self.assertIn("started", self.output(instance))
        self.assertNotIn("late", self.output(instance))
        self.assertIs(self.manager.info(instance).error.code, ErrorCode.EXECUTION_TIMEOUT)
