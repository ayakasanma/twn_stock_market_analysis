# backend/services/job_registry.py - in-process background job tracking
from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Any, Callable


_MAX_JOBS = 200
_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_write_lock = threading.Lock()


def _prune_terminal_jobs_locked() -> None:
    if len(_jobs) <= _MAX_JOBS:
        return
    terminal = [
        (job.get("updated_at") or job.get("created_at") or "", job_id)
        for job_id, job in _jobs.items()
        if job.get("status") in {"completed", "failed"}
    ]
    terminal.sort()
    overflow = len(_jobs) - _MAX_JOBS
    for _, job_id in terminal[:overflow]:
        _jobs.pop(job_id, None)


def create_job(name: str) -> str:
    job_id = str(uuid.uuid4())[:12]
    now_s = datetime.now().isoformat(timespec="seconds")
    with _lock:
        _jobs[job_id] = {
            "id": job_id,
            "name": name,
            "status": "pending",
            "progress": 0,
            "message": "",
            "result": None,
            "error": None,
            "created_at": now_s,
            "updated_at": now_s,
        }
        _prune_terminal_jobs_locked()
    return job_id


def update_job(job_id: str, **kwargs: Any) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return
        job.update(kwargs)
        job["updated_at"] = datetime.now().isoformat(timespec="seconds")


def get_job(job_id: str) -> dict[str, Any] | None:
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def run_in_background(
    job_id: str,
    fn: Callable[[], Any],
    *,
    exclusive_write: bool = True,
) -> None:
    def _runner():
        if exclusive_write:
            update_job(job_id, status="pending", message="等待其他背景寫入任務完成")
            with _write_lock:
                _execute()
        else:
            _execute()

    def _execute():
        update_job(job_id, status="running", progress=5, message="執行中")
        try:
            result = fn()
            update_job(
                job_id,
                status="completed",
                progress=100,
                message="完成",
                result=result,
            )
        except Exception as exc:
            update_job(
                job_id,
                status="failed",
                progress=100,
                message=str(exc),
                error=str(exc),
            )
        with _lock:
            _prune_terminal_jobs_locked()

    threading.Thread(target=_runner, daemon=True).start()
