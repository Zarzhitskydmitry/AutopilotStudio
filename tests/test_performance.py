import os
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from autopilot_studio import ipc
from autopilot_studio.contracts import ErrorCode, InstanceState, ProjectId, RunError
from autopilot_studio.dispatcher import _dispatch, main
from autopilot_studio.performance import (
    MIB,
    PROFILES,
    ResourceLimits,
    adaptive_profile,
    resource_limits,
)
from autopilot_studio.runtime import RunManager, RunSpec


class ProfileTests(unittest.TestCase):
    def test_cli_profiles_preserve_manual_overrides(self):
        with (
            patch("autopilot_studio.dispatcher.RuntimeClient") as factory,
            redirect_stdout(StringIO()),
        ):
            client = factory.return_value.__enter__.return_value
            client.call.return_value = {
                "hardware": {"cores": 8, "available": 8 * 1024 * MIB, "adapters": []}
            }
            self.assertEqual(main(["performance"]), 0)
            client.call.assert_called_once_with("performance", {})
            self.assertEqual(
                main(["performance-configure", "--profile", "adaptive", "--fps", "24", "--no-gpu"]),
                0,
            )
            operation, limits = client.call.call_args.args
            self.assertEqual(operation, "performance.configure")
            self.assertEqual(limits["fps"], 24)
            self.assertFalse(limits["gpu"])
            self.assertEqual(
                main(
                    [
                        "start",
                        "fixture.py",
                        "--project",
                        str(uuid4()),
                        "--trust",
                        "--cpu-percent",
                        "20",
                        "--ram-mib",
                        "96",
                    ]
                ),
                0,
            )
            self.assertEqual(client.call.call_args.args[1]["cpu_percent"], 20)
            self.assertEqual(client.call.call_args.args[1]["ram_mib"], 96)

    def test_presets_are_bounded_and_adaptive_handles_unknown(self):
        eco, balanced, maximum = PROFILES.values()
        self.assertLess(eco.fps, balanced.fps)
        self.assertGreater(maximum.cache_mib, balanced.cache_mib)
        self.assertFalse(adaptive_profile(None, None, None).gpu)
        self.assertFalse(adaptive_profile(16, 8 * 1024 * MIB, False).gpu)
        self.assertTrue(adaptive_profile(16, 8 * 1024 * MIB, True).gpu)
        self.assertEqual(resource_limits(eco, {"fps": 18}).fps, 18)
        for invalid in (
            {"fps": True},
            {"owner_mib": 256, "cache_mib": 16},
            {"extra": 1},
            {"gpu": "yes"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                resource_limits(eco, invalid)


@unittest.skipUnless(os.name == "nt", "requires Windows hardware and jobs")
class WindowsPerformanceTests(unittest.TestCase):
    def test_resource_limits_survive_dispatcher_restart(self):
        with TemporaryDirectory() as folder:
            state = Path(folder) / "fixture.state"
            with RunManager(safety_path=state) as first:
                first.set_performance(PROFILES["eco"])
            with RunManager(safety_path=state) as second:
                self.assertEqual(second.performance()["limits"], PROFILES["eco"].wire())
            state.with_suffix(".performance.json").write_text("{invalid", encoding="utf-8")
            with RunManager(safety_path=state) as third:
                self.assertEqual(third.performance()["limits"], ResourceLimits().wire())

    def test_hardware_and_counter_aggregation(self):
        from autopilot_studio._performance_win32 import HardwareMonitor, gpu_percent

        rows = [
            ("pid_1_luid_0_phys_0_eng_0", 17.0),
            ("pid_2_luid_0_phys_0_eng_0", 23.0),
            ("pid_1_luid_0_phys_0_eng_1", 18.0),
            ("pid_40_luid_0_phys_0_eng_1", float("nan")),
        ]
        self.assertEqual(gpu_percent(rows), 40.0)
        self.assertEqual(gpu_percent(rows, 1), 18.0)
        self.assertIsNone(gpu_percent([]))
        monitor = HardwareMonitor()
        self.addCleanup(monitor.close)
        first = monitor.read({"self": os.getpid()})
        self.assertIsNone(first["cpu"])
        time.sleep(0.55)
        status = monitor.read({"self": os.getpid()})
        self.assertGreater(status["cores"], 0)
        self.assertGreater(status["total"], 0)
        self.assertGreaterEqual(status["cpu"], 0)
        self.assertLessEqual(status["cpu"], 100)
        self.assertGreater(status["runs"]["self"]["ram"], 0)
        if status["gpu"] is not None:
            self.assertLessEqual(status["gpu"], 100)

    def test_cpu_and_memory_caps_preserve_existing_job_limits(self):
        import ctypes as c
        from ctypes import wintypes as w

        from autopilot_studio import _run_job as job

        instance = job.ProcessJob(None, single_process=True)
        self.addCleanup(instance.close)
        instance.limit(25, 96 * MIB)
        limits = job._ExtendedLimit()
        self.assertTrue(job._query(instance.handle, 9, c.byref(limits), c.sizeof(limits), None))
        self.assertEqual(limits.basic.active_limit, 1)
        self.assertEqual(limits.job_memory, 96 * MIB)
        self.assertEqual(limits.basic.flags & 0x2208, 0x2208)
        rate = (w.DWORD * 2)()
        self.assertTrue(job._query(instance.handle, 15, c.byref(rate), c.sizeof(rate), None))
        self.assertEqual(list(rate), [5, 2500])

    def test_dispatcher_profile_limits_running_instances_and_worker_memory(self):
        with TemporaryDirectory() as folder, RunManager() as manager:
            root = Path(folder)
            identity = ProjectId(uuid4())
            limits = replace(PROFILES["eco"], runs=1, ram_mib=300)

            def call(name, args):
                return _dispatch(manager, ipc.Request(uuid4(), name, args))

            self.assertEqual(call("performance.configure", limits.wire()).result, limits.wire())
            source = root / "fixture.py"
            source.write_text(
                """
from os import getenv
from autopilot_studio.api import sleep
assert getenv('OMP_THREAD_LIMIT') == '1'
try:
    memory = bytearray(160 * 1024 * 1024)
except MemoryError:
    print('memory limited', flush=True)
else:
    raise AssertionError('memory allocation exceeded the limit')
sleep(20)
""",
                encoding="utf-8",
            )
            arguments = {
                "project_id": str(identity),
                "script": str(source),
                "trusted": True,
                "capture_output": True,
                "ram_mib": 96,
            }
            with self.assertRaises(ValueError):
                call("start", {**arguments, "ram_mib": False})
            launched = call("start", arguments)
            started = manager.wait_operation(launched.operation_id, timeout=10)
            self.assertIsNone(started.error)
            with self.assertRaises(RunError) as error:
                manager.start(RunSpec(identity, source, trusted=True))
            self.assertEqual(error.exception.code, ErrorCode.QUEUE_FULL)
            with self.assertRaises(RunError):
                call("performance.configure", ResourceLimits().wire())
            end = time.monotonic() + 8
            while not any(
                row.text == "memory limited" for row in manager.journal(started.instance_id)
            ):
                self.assertLess(time.monotonic(), end, manager.info(started.instance_id))
                time.sleep(0.025)
            result = call("performance", {}).result
            self.assertEqual(result["active"], 1)
            self.assertEqual(result["limits"]["fps"], 12)
            self.assertGreater(result["hardware"]["runs"][str(started.instance_id)]["ram"], 0)
            finished = manager.wait_operation(manager.stop(started.instance_id), timeout=10)
            self.assertIsNone(finished.error)
            self.assertIs(manager.info(started.instance_id).status.state, InstanceState.STOPPED)
            self.assertEqual(
                call("performance.configure", ResourceLimits().wire()).result["runs"], 32
            )

    def test_job_configuration_failure_prevents_script_execution(self):
        with TemporaryDirectory() as folder, RunManager() as manager:
            root = Path(folder)
            marker = root / "executed.txt"
            script = root / "probe.py"
            script.write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8"
            )
            with patch("autopilot_studio._run_job.ProcessJob.limit", side_effect=OSError):
                operation = manager.start(
                    RunSpec(ProjectId(uuid4()), script, trusted=True, cpu_percent=10)
                )
                finished = manager.wait_operation(operation, timeout=10)
            self.assertEqual(finished.error.code, ErrorCode.UNSUPPORTED)
            self.assertFalse(marker.exists())
            self.assertTrue(manager.info(finished.instance_id).cleanup_confirmed)

    def test_gpu_unknown_is_distinct_from_no_hardware_adapter(self):
        from autopilot_studio import _performance_win32 as win

        with (
            patch.object(win, "_adapters", return_value=[]),
            patch.object(win, "_GpuCounters") as counter,
        ):
            monitor = win.HardwareMonitor()
            self.addCleanup(monitor.close)
            data = monitor.read({})
            self.assertEqual(data["adapters"], [])
            self.assertIsNone(data["gpu"])
            counter.assert_not_called()
        with (
            patch.object(win, "_adapters", return_value=None),
            patch.object(win, "_GpuCounters", side_effect=OSError),
        ):
            monitor = win.HardwareMonitor()
            self.addCleanup(monitor.close)
            data = monitor.read({})
            self.assertIsNone(data["adapters"])
            self.assertIsNone(data["gpu"])

    def test_basic_render_driver_is_software_even_without_dxgi_flag(self):
        from autopilot_studio._performance_win32 import _Adapter, _hardware_adapter

        adapter = _Adapter(name="Microsoft Basic Render Driver")
        self.assertFalse(_hardware_adapter(adapter))
        adapter.name = "Other description"
        adapter.ids[0], adapter.ids[1] = 0x1414, 0x008C
        self.assertFalse(_hardware_adapter(adapter))
        adapter.ids[0], adapter.ids[1] = 0x1002, 0x744C
        self.assertTrue(_hardware_adapter(adapter))
        adapter.flags = 2
        self.assertFalse(_hardware_adapter(adapter))

    def test_gpu_counter_query_releases_handle_when_provider_is_missing(self):
        from autopilot_studio import _performance_win32 as win

        closed = []

        def fake_api(library, name, *types):
            def open_query(source, user, output):
                output._obj.value = 42
                return 0

            calls = {
                "PdhOpenQueryW": open_query,
                "PdhAddEnglishCounterW": lambda *args: 1,
                "PdhCloseQuery": lambda handle: closed.append(handle.value),
            }
            return calls.get(name, lambda *args: 0)

        with patch.object(win, "_api", side_effect=fake_api):
            counters = win._GpuCounters()
        self.assertEqual(closed, [42])
        self.assertEqual(counters.read(), [])
        counters.close()
        self.assertEqual(closed, [42])
