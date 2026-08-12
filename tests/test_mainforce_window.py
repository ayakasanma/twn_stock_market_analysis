import os
import signal
import subprocess
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts.ops import gcp_pipeline, oci_pipeline
from scripts.ops.mainforce_window import (
    CHILD_MARKER,
    DEADLINE_EXIT_CODE,
    MainforceWindowError,
    SUPERVISOR_PID_ENV,
    TAIPEI,
    _install_forwarding_handlers,
    _restore_handlers,
    mainforce_lease_expiry_utc,
    supervise_mainforce,
)


class FakeClock:
    def __init__(self, current: datetime):
        self.current = current
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)


class ImmediateProcess:
    pid = 123

    def __init__(self):
        self.killed = False

    def poll(self):
        return -9 if self.killed else None

    def wait(self, timeout=None):
        if self.killed:
            return -9
        return 0

    def kill(self):
        self.killed = True


class HangingProcess:
    pid = 456

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.killed = False

    def poll(self):
        return -9 if self.killed else None

    def wait(self, timeout=None):
        if self.killed:
            return -9
        self.clock.current += timedelta(seconds=float(timeout or 0))
        raise subprocess.TimeoutExpired(["child"], timeout)

    def kill(self):
        self.killed = True


class BoundaryCompletionProcess(ImmediateProcess):
    def __init__(self, clock: FakeClock):
        super().__init__()
        self.clock = clock

    def wait(self, timeout=None):
        if self.killed:
            return -9
        self.clock.current = datetime(2026, 8, 12, 18, 18, 0, tzinfo=TAIPEI)
        return 0


class TermExitProcess(HangingProcess):
    def __init__(self, clock: FakeClock):
        super().__init__(clock)
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def wait(self, timeout=None):
        if self.exited:
            return 0
        return super().wait(timeout=timeout)


class ParentSignalProcess(ImmediateProcess):
    def __init__(self):
        super().__init__()
        self.terminated = False

    def wait(self, timeout=None):
        if self.killed:
            return -9
        handler = signal.getsignal(signal.SIGTERM)
        self.assert_handler = callable(handler)
        handler(int(signal.SIGTERM), None)
        return -int(signal.SIGTERM)

    def terminate(self):
        self.terminated = True

    def send_signal(self, _signum):
        self.terminated = True


class MainforceWindowTests(unittest.TestCase):
    def test_early_execution_waits_until_1755_before_spawning(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 54, 30, tzinfo=TAIPEI))
        calls = []

        def popen(command, **kwargs):
            calls.append((command, kwargs, clock.now()))
            return ImmediateProcess()

        code = supervise_mainforce(
            ["python", "coordinator.py"],
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            popen_factory=popen,
        )

        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [30.0])
        self.assertEqual(calls[0][2].strftime("%H:%M:%S"), "17:55:00")
        self.assertEqual(calls[0][1]["env"][CHILD_MARKER], "1")
        self.assertEqual(
            calls[0][1]["env"][SUPERVISOR_PID_ENV], str(os.getpid())
        )

    def test_execution_at_1757_is_refused_without_spawning(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 57, 0, tzinfo=TAIPEI))
        calls = []

        with self.assertRaisesRegex(MainforceWindowError, "17:57"):
            supervise_mainforce(
                ["python", "coordinator.py"],
                now_fn=clock.now,
                sleep_fn=clock.sleep,
                popen_factory=lambda *args, **kwargs: calls.append((args, kwargs)),
            )

        self.assertEqual(calls, [])

    def test_hanging_child_group_is_terminated_and_killed_at_cutoff(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 56, 55, tzinfo=TAIPEI))
        process = HangingProcess(clock)
        signals: list[bool] = []

        def terminate_group(target, *, force):
            self.assertIs(target, process)
            signals.append(force)
            if force:
                process.killed = True

        code = supervise_mainforce(
            ["python", "coordinator.py"],
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            popen_factory=lambda *args, **kwargs: process,
            terminate_group_fn=terminate_group,
        )

        self.assertEqual(code, DEADLINE_EXIT_CODE)
        self.assertEqual(signals, [False, True])
        self.assertEqual(clock.current.strftime("%H:%M:%S"), "18:18:00")

    def test_completion_observed_at_hard_cutoff_fails_closed(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 56, 55, tzinfo=TAIPEI))
        process = BoundaryCompletionProcess(clock)
        signals: list[bool] = []

        def terminate_group(target, *, force):
            self.assertIs(target, process)
            signals.append(force)
            if force:
                process.killed = True

        code = supervise_mainforce(
            ["python", "coordinator.py"],
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            popen_factory=lambda *args, **kwargs: process,
            terminate_group_fn=terminate_group,
        )

        self.assertEqual(code, DEADLINE_EXIT_CODE)
        self.assertEqual(signals, [False, True])

    def test_hard_kill_is_unconditional_after_leader_exits_on_term(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 56, 55, tzinfo=TAIPEI))
        process = TermExitProcess(clock)
        signals: list[bool] = []

        def terminate_group(target, *, force):
            self.assertIs(target, process)
            signals.append(force)
            if not force:
                # Simulate the group leader exiting promptly while a
                # TERM-ignoring descendant remains in the original PGID.
                process.exited = True

        code = supervise_mainforce(
            ["python", "coordinator.py"],
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            popen_factory=lambda *args, **kwargs: process,
            terminate_group_fn=terminate_group,
        )

        self.assertEqual(code, DEADLINE_EXIT_CODE)
        self.assertEqual(signals, [False, True])

    def test_gcp_lease_expiry_is_the_same_day_at_1819_taipei(self):
        now = datetime(2026, 8, 12, 17, 55, tzinfo=TAIPEI)
        self.assertEqual(
            mainforce_lease_expiry_utc(now),
            datetime(2026, 8, 12, 10, 19, tzinfo=timezone.utc),
        )
        with self.assertRaisesRegex(MainforceWindowError, "already passed"):
            mainforce_lease_expiry_utc(
                datetime(2026, 8, 12, 18, 19, tzinfo=TAIPEI)
            )

    def test_parent_termination_signal_is_forwarded_to_child_group(self):
        process = ImmediateProcess()
        installed: dict[int, object] = {}

        def install(signum, handler):
            installed[int(signum)] = handler

        with patch(
            "scripts.ops.mainforce_window.signal.getsignal", return_value="previous"
        ), patch(
            "scripts.ops.mainforce_window.signal.signal", side_effect=install
        ) as set_handler, patch(
            "scripts.ops.mainforce_window._signal_process_group"
        ) as forward:
            previous, state = _install_forwarding_handlers(process)
            installed[int(signal.SIGTERM)](int(signal.SIGTERM), None)
            _restore_handlers(previous)

        self.assertEqual(state["signal"], int(signal.SIGTERM))
        forward.assert_called_once_with(process, int(signal.SIGTERM))
        self.assertGreaterEqual(set_handler.call_count, 2)

    def test_parent_signal_returns_nonzero_and_still_forces_cleanup(self):
        clock = FakeClock(datetime(2026, 8, 12, 17, 56, tzinfo=TAIPEI))
        process = ParentSignalProcess()

        code = supervise_mainforce(
            ["python", "coordinator.py"],
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            popen_factory=lambda *args, **kwargs: process,
        )

        self.assertTrue(process.assert_handler)
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertEqual(code, 128 + int(signal.SIGTERM))

    def test_gcp_outer_wait_runs_before_constructing_the_object_store(self):
        with patch.dict(os.environ, {CHILD_MARKER: ""}), patch(
            "scripts.ops.gcp_pipeline.supervise_mainforce", return_value=7
        ) as supervisor, patch(
            "scripts.ops.gcp_pipeline.GCSObjectStore"
        ) as object_store:
            code = gcp_pipeline.main(["--bucket", "bucket", "run", "mainforce"])

        self.assertEqual(code, 7)
        supervisor.assert_called_once()
        object_store.assert_not_called()

    def test_oci_parent_validates_mount_then_waits_before_pipeline_lock(self):
        with patch.dict(os.environ, {CHILD_MARKER: ""}), patch(
            "scripts.ops.oci_pipeline.supervise_mainforce", return_value=8
        ) as supervisor, patch(
            "scripts.ops.oci_pipeline.validate_data_root", return_value={"status": "ok"}
        ) as validate_root:
            code = oci_pipeline.main(["run", "mainforce"])

        self.assertEqual(code, 8)
        supervisor.assert_called_once()
        validate_root.assert_called_once()

    def test_oci_supervised_child_revalidates_mount_before_lock(self):
        events: list[str] = []

        @contextmanager
        def lock(_path):
            events.append("lock")
            yield

        with patch.dict(os.environ, {CHILD_MARKER: "1"}), patch(
            "scripts.ops.oci_pipeline.validate_data_root",
            side_effect=lambda _root: events.append("validate") or {"status": "ok"},
        ), patch(
            "scripts.ops.oci_pipeline.exclusive_lock", new=lock
        ), patch(
            "scripts.ops.oci_pipeline.require_shadow_cutover_acceptance"
        ), patch(
            "scripts.ops.oci_pipeline.run_pipeline",
            side_effect=lambda _args: events.append("run") or 0,
        ):
            code = oci_pipeline.main(["run", "mainforce"])

        self.assertEqual(code, 0)
        self.assertEqual(events, ["validate", "lock", "run"])


if __name__ == "__main__":
    unittest.main()
