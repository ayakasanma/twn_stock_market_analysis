#!/usr/bin/env python3
"""Absolute Taipei launch window for the persistent mainforce coordinator.

The wrapper deliberately waits before the GCP authority lease or OCI pipeline
lock is acquired.  Its child is the complete coordinator, not only the source
refresh stage, so materialization, promotion, packaging, evidence finalization,
and cleanup all share the same hard wall-clock cutoff.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import datetime, time as wall_time, timedelta, timezone
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo


TAIPEI = ZoneInfo("Asia/Taipei")
NOT_BEFORE = wall_time(17, 55)
REFUSE_AT = wall_time(17, 57)
CHILD_CUTOFF = wall_time(18, 18)
GCP_LEASE_EXPIRES_AT = wall_time(18, 19)
CHILD_MARKER = "TWN_STOCK_MAINFORCE_WINDOW_CHILD"
SUPERVISOR_PID_ENV = "TWN_STOCK_MAINFORCE_SUPERVISOR_PID"
DEADLINE_EXIT_CODE = 124
REAP_TIMEOUT_SECONDS = 5.0
TERM_GRACE_SECONDS = 5.0


class MainforceWindowError(RuntimeError):
    """The absolute mainforce launch/deadline contract could not be met."""


def _taipei_now(now_fn: Callable[[], datetime]) -> datetime:
    current = now_fn()
    if current.tzinfo is None or current.utcoffset() is None:
        raise MainforceWindowError("mainforce window clock must be timezone-aware")
    return current.astimezone(TAIPEI)


def _at(current: datetime, value: wall_time) -> datetime:
    return datetime.combine(current.date(), value, tzinfo=TAIPEI)


def is_mainforce_window_child(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return values.get(CHILD_MARKER) == "1"


def mainforce_lease_expiry_utc(now: datetime | None = None) -> datetime:
    current = now or datetime.now(TAIPEI)
    if current.tzinfo is None or current.utcoffset() is None:
        raise MainforceWindowError("mainforce lease clock must be timezone-aware")
    taipei_now = current.astimezone(TAIPEI)
    expiry = _at(taipei_now, GCP_LEASE_EXPIRES_AT)
    if taipei_now >= expiry:
        raise MainforceWindowError("mainforce GCP lease expiry has already passed")
    return expiry.astimezone(timezone.utc)


def _popen_group_kwargs() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _terminate_process_group(process: subprocess.Popen[object], *, force: bool) -> None:
    if os.name == "nt":
        if force:
            process.kill()
            return
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                process.send_signal(ctrl_break)
                return
            except OSError:
                pass
        process.terminate()
        return

    try:
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        return


def _signal_process_group(process: subprocess.Popen[object], signum: int) -> None:
    """Forward one parent signal to the isolated child process group."""

    if os.name == "nt":
        _terminate_process_group(process, force=False)
        return
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        return


def _process_group_exists(pgid: int) -> bool:
    if os.name == "nt":
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _install_forwarding_handlers(
    process: subprocess.Popen[object],
) -> tuple[dict[int, object], dict[str, int | None]]:
    previous: dict[int, object] = {}
    state: dict[str, int | None] = {"signal": None}

    def forward(signum: int, _frame: object) -> None:
        state["signal"] = signum
        _signal_process_group(process, signum)

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[int(signum)] = signal.getsignal(signum)
            signal.signal(signum, forward)
        except (OSError, ValueError):
            # ``signal.signal`` is restricted to the interpreter's main
            # thread.  Production coordinators run there; dependency tests may
            # invoke the helper from a worker and still retain final cleanup.
            previous.pop(int(signum), None)
    return previous, state


def _restore_handlers(previous: Mapping[int, object]) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, handler)
        except (OSError, ValueError):
            continue


def _force_cleanup_group(
    process: subprocess.Popen[object],
    *,
    terminate_group_fn: Callable[..., None],
    group_exists_fn: Callable[[int], bool],
    sleep_fn: Callable[[float], None],
) -> None:
    """Unconditionally kill/reap the original group, including descendants."""

    # Never key the hard kill off the group leader's poll result.  A leader
    # can exit promptly on SIGTERM while a descendant in the same group
    # ignores it; the original PGID must still receive SIGKILL.
    terminate_group_fn(process, force=True)
    try:
        process.wait(timeout=REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise MainforceWindowError(
            "mainforce child process did not exit after SIGKILL"
        ) from exc

    if os.name == "nt":
        return
    deadline = time.monotonic() + REAP_TIMEOUT_SECONDS
    while group_exists_fn(process.pid):
        if time.monotonic() >= deadline:
            raise MainforceWindowError(
                "mainforce child process group still exists after SIGKILL"
            )
        # Use real time here: an injected wall clock must not make the
        # descendant-reap verification an unbounded loop.
        time.sleep(0.05)


def supervise_mainforce(
    command: Sequence[str],
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(TAIPEI),
    sleep_fn: Callable[[float], None] = time.sleep,
    popen_factory: Callable[..., subprocess.Popen[object]] = subprocess.Popen,
    terminate_group_fn: Callable[..., None] = _terminate_process_group,
    group_exists_fn: Callable[[int], bool] = _process_group_exists,
) -> int:
    """Run one coordinator inside the absolute Taipei mainforce window."""

    if not command:
        raise MainforceWindowError("mainforce child command is empty")

    current = _taipei_now(now_fn)
    window_anchor = current
    not_before = _at(window_anchor, NOT_BEFORE)
    while current < not_before:
        sleep_fn(min(60.0, (not_before - current).total_seconds()))
        current = _taipei_now(now_fn)

    refuse_at = _at(window_anchor, REFUSE_AT)
    if current >= refuse_at:
        raise MainforceWindowError(
            "mainforce child start refused at or after 17:57 Asia/Taipei"
        )

    cutoff = _at(window_anchor, CHILD_CUTOFF)
    child_env = os.environ.copy()
    child_env[CHILD_MARKER] = "1"
    # The coordinator's process-only Cloud Run memory fallback cannot see this
    # outer waiter through RUSAGE_SELF/RUSAGE_CHILDREN.  Pass only the actual
    # parent PID; the child must match it to getppid() and read the kernel's
    # VmHWM for that exact live process before accepting fallback evidence.
    child_env[SUPERVISOR_PID_ENV] = str(os.getpid())
    process = popen_factory(
        list(command),
        env=child_env,
        **_popen_group_kwargs(),
    )
    previous_handlers, signal_state = _install_forwarding_handlers(process)
    term_at = cutoff - timedelta(seconds=TERM_GRACE_SECONDS)
    outcome: int | None = None
    deadline_path = False
    try:
        while True:
            if signal_state["signal"] is not None:
                outcome = 128 + int(signal_state["signal"])
                break

            before = _taipei_now(now_fn)
            if before >= term_at:
                deadline_path = True
                break

            returncode = process.poll()
            after_poll = _taipei_now(now_fn)
            if signal_state["signal"] is not None:
                outcome = 128 + int(signal_state["signal"])
                break
            if returncode is not None:
                if after_poll >= cutoff:
                    deadline_path = True
                    break
                outcome = int(returncode)
                break

            remaining = (term_at - after_poll).total_seconds()
            if remaining <= 0:
                deadline_path = True
                break
            try:
                returncode = process.wait(timeout=min(60.0, remaining))
            except subprocess.TimeoutExpired:
                continue
            after_wait = _taipei_now(now_fn)
            if signal_state["signal"] is not None:
                outcome = 128 + int(signal_state["signal"])
                break
            if after_wait >= cutoff:
                deadline_path = True
                break
            outcome = int(returncode)
            break

        if deadline_path:
            print(
                "ERROR: mainforce coordinator reached its 18:17:55 termination "
                "guard; enforcing the absolute 18:18 Asia/Taipei cutoff",
                file=sys.stderr,
                flush=True,
            )
            terminate_group_fn(process, force=False)
            while _taipei_now(now_fn) < cutoff:
                remaining = (cutoff - _taipei_now(now_fn)).total_seconds()
                if remaining <= 0:
                    break
                if process.poll() is None:
                    try:
                        process.wait(timeout=min(1.0, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                else:
                    sleep_fn(min(1.0, remaining))
            outcome = DEADLINE_EXIT_CODE
        if outcome is None:
            raise MainforceWindowError("mainforce supervisor ended without an outcome")
        return outcome
    finally:
        cleanup_error: Exception | None = None
        try:
            _force_cleanup_group(
                process,
                terminate_group_fn=terminate_group_fn,
                group_exists_fn=group_exists_fn,
                sleep_fn=sleep_fn,
            )
        except Exception as exc:  # preserve cleanup failure over false success
            cleanup_error = exc
        finally:
            _restore_handlers(previous_handlers)
        if cleanup_error is not None:
            raise cleanup_error
