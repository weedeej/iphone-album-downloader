import threading
import time
import unittest
from contextlib import contextmanager

from album_copier.parallel import MAX_WORKERS, run_jobs


class Session:
    def __init__(self):
        self.owner = threading.get_ident()


class Source(Session):
    def __init__(self):
        super().__init__()
        self.opened = []
        self.closed = []
        self.lock = threading.Lock()

    @contextmanager
    def worker_session(self):
        session = Session()
        with self.lock:
            self.opened.append(session)
        try:
            yield session
        finally:
            assert session.owner == threading.get_ident()
            with self.lock:
                self.closed.append(session)


class ParallelTests(unittest.TestCase):
    def test_parallel_jobs_run_once_and_reuse_thread_owned_sessions(self):
        source = Source()
        barrier = threading.Barrier(MAX_WORKERS)
        completed = []
        lock = threading.Lock()

        def work(session, job, stop):
            self.assertEqual(session.owner, threading.get_ident())
            if job < MAX_WORKERS:
                barrier.wait(timeout=5)
            with lock:
                completed.append(job)

        jobs = list(range(40))
        run_jobs(source, jobs, threading.Event(), work, max_workers=50)
        self.assertCountEqual(completed, jobs)
        self.assertEqual(len(source.opened), MAX_WORKERS - 1)
        self.assertEqual(len({s.owner for s in [source, *source.opened]}), MAX_WORKERS)
        self.assertCountEqual(source.closed, source.opened)

    def test_single_job_and_legacy_source_use_current_thread(self):
        source = Source()
        for phone, jobs in ((source, [1]), (source, []), (Session(), [1, 2, 3])):
            completed = []

            def work(session, job, stop):
                self.assertIs(session, phone)
                self.assertEqual(threading.get_ident(), session.owner)
                completed.append(job)

            run_jobs(phone, jobs, threading.Event(), work)
            self.assertEqual(completed, jobs)
        self.assertEqual(source.opened, [])

    def test_first_fatal_error_stops_queue_and_drains_published_work(self):
        source = Source()
        barrier = threading.Barrier(3)
        cancel = threading.Event()
        primary = OSError("disk full")
        published = []

        def work(session, job, stop):
            self.assertLess(job, 3)
            barrier.wait(timeout=5)
            if job == 0:
                raise primary
            deadline = time.monotonic() + 5
            while not stop.is_set():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.001)
            if job == 1:
                published.append(job)
            else:
                raise InterruptedError("sibling stopped")

        with self.assertRaises(OSError) as caught:
            run_jobs(source, list(range(10)), cancel, work)
        self.assertIs(caught.exception, primary)
        self.assertFalse(cancel.is_set())
        self.assertEqual(published, [1])
        self.assertCountEqual(source.closed, source.opened)

    def test_cancellation_stops_queue_and_closes_sessions(self):
        source = Source()
        barrier = threading.Barrier(3)
        cancel = threading.Event()
        started = []
        lock = threading.Lock()

        def work(session, job, stop):
            with lock:
                started.append(job)
            barrier.wait(timeout=5)
            if job == 0:
                cancel.set()
            barrier.wait(timeout=5)
            self.assertTrue(stop.is_set())

        run_jobs(source, list(range(20)), cancel, work)
        self.assertCountEqual(started, (0, 1, 2))
        self.assertCountEqual(source.closed, source.opened)
        opened = len(source.opened)
        run_jobs(source, [1, 2], cancel, work)
        self.assertEqual(len(source.opened), opened)

    def test_startup_failure_propagates_after_other_lane_finishes(self):
        barrier = threading.Barrier(2)

        class BrokenSource(Session):
            def worker_session(self):
                barrier.wait(timeout=5)
                raise OSError("USB unavailable")

        progress = []

        def work(session, job, stop):
            barrier.wait(timeout=5)
            progress.append(job)

        with self.assertRaisesRegex(OSError, "USB unavailable"):
            run_jobs(BrokenSource(), [1, 2], threading.Event(), work)
        self.assertEqual(len(progress), 1)
