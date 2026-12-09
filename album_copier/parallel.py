"""Bounded file workers that keep each USB session on its owning thread."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event, Lock
from typing import TypeVar


Source = TypeVar("Source")
Job = TypeVar("Job")
DEFAULT_WORKERS = 3
MAX_WORKERS = 4


class StopSignal:
    def __init__(self, cancel: Event, failed: Event):
        self._cancel = cancel
        self._failed = failed

    def is_set(self) -> bool:
        return self._cancel.is_set() or self._failed.is_set()


def run_jobs(
    source: Source, jobs: Sequence[Job], cancel: Event,
    work: Callable[[Source, Job, StopSignal], None], *, max_workers: int = DEFAULT_WORKERS,
) -> None:
    """Run each job once, joining in-flight work before propagating a failure.

    The caller already owns one session. Each additional lane opens, reuses
    and closes its own session on a single thread. A job records publication
    before it returns, including when another lane is stopping the batch.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be positive")
    if not jobs or cancel.is_set():
        return
    factory = getattr(source, "worker_session", None)
    lanes = min(max_workers, MAX_WORKERS, len(jobs)) if callable(factory) else 1
    failed = Event()
    stop = StopSignal(cancel, failed)
    if lanes == 1:
        for job in jobs:
            if stop.is_set():
                break
            work(source, job, stop)
        return

    pending = iter(jobs)
    # Start the first, usually largest, file on the already-connected lane.
    first = next(pending)
    end = object()
    lock = Lock()
    first_error = None

    def take():
        with lock:
            return end if stop.is_set() else next(pending, end)

    def stop_with(exc):
        nonlocal first_error
        with lock:
            if first_error is None:
                first_error = exc
                failed.set()

    def lane(open_session, job):
        try:
            if job is end:
                return
            with open_session() as local:
                while job is not end and not stop.is_set():
                    try:
                        work(local, job, stop)
                    except BaseException as exc:
                        # Wake sibling lanes before this session starts closing.
                        stop_with(exc)
                        return
                    job = take()
        except BaseException as exc:
            stop_with(exc)

    with ThreadPoolExecutor(max_workers=lanes - 1, thread_name_prefix="album-copy") as pool:
        try:
            workers = [pool.submit(lane, factory, take()) for _ in range(lanes - 1)]
            lane(lambda: nullcontext(source), first)
            for worker in workers:
                worker.result()
        except BaseException as exc:
            stop_with(exc)
    if first_error is not None:
        raise first_error
