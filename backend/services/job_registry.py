# backend/services/job_registry.py - in-process background job tracking
from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Any, Callable


_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def create_job(name: str) -> str:
    job_id = str(uuid.uuid4())[:12]
    with _lock:
        _jobs[job_id] = {
            "id": job_id,
            "name": name,
            "status": "pending",
            "progress": 0,
            "message": "",
            "result": None,
            "error": None,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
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


def run_in_background(job_id: str, fn: Callable[[], Any]) -> None:
    def _runner():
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

    threading.Thread(target=_runner, daemon=True).start()
