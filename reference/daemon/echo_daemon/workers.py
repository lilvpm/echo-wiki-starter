"""Bounded slow-operation lanes; each job owns its database connection.

The scheduler retains workspace/slot reservations until a job returns. Workers
never share SQLite connections or a mutable Running object with the scheduler.
No worker invents work or grants approval. Shutdown stops admission and drains
existing jobs before releasing the singleton daemon lock.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import logging
import os
import time

from . import db, operations, capacity, force_resources, note_digest


@dataclass
class Job:
    future: object
    task_id: int | None
    lock: str | None
    operation: str
    started: float


class Workers:
    def __init__(self, daemon):
        self.d = daemon
        self.jobs = {}
        # Only finalization of an already-exited task can enter this queue. One
        # reservation per task; recover() rebuilds it from durable running rows.
        # Never put new launches or arbitrary periodic work in an executor queue.
        self.finalizations = {}
        self.last = {}
        # Task slots plus separate review, integration, quota and notification lanes.
        self.pool = ThreadPoolExecutor(max_workers=(max(1, os.cpu_count() or 1) if force_resources.configured(daemon.cfg) or capacity.enabled(daemon.cfg) else int(daemon.cfg.daemon.get('max_concurrent', 1))) + 4,
                                       thread_name_prefix='echo-operation')
        self.completion_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='echo-completion')

    def submit(self, key, operation, *, task_id=None, lock=None, args=()):
        if key in self.jobs or key in self.finalizations or self.d.stopping:
            return False
        if operation == 'finalize':
            task = db.get(self.d.conn, task_id)
            db.event(self.d.conn, task_id, 'finalization_queued',
                     {'log_path': task['log_path'], 'started_at': task['started_at'], 'args': args})
            self.finalizations[key] = (Job(None, task_id, lock, operation, time.monotonic()), args)
            self._drain_finalizations()
            return True
        completion = operation == 'close'
        if completion and self._completions() >= 2:
            return False  # queued cancellation/closure remains in the task table
        if task_id is not None:
            tasks = self.active_tasks()
            active = {tid: (db.get(self.d.conn, tid), r.lock) for tid, r in self.d.running.items()}
            active.update({job.task_id: (db.get(self.d.conn, job.task_id), job.lock) for job in tasks})
            if not completion and force_resources.count_wait(self.d.cfg, self.d.conn, db.get(self.d.conn, task_id), active):
                return False
            if operation == 'launch' and sum(j.operation == 'launch' for j in tasks) >= max(1, os.cpu_count() or 1):
                return False
            if lock and (any(job.lock == lock for job in tasks) or
                         any(r.lock == lock for r in self.d.running.values())):
                return False
        pool = self.completion_pool if completion else self.pool
        self.jobs[key] = Job(pool.submit(self._run, operation, task_id, args),
                             task_id, lock, operation, time.monotonic())
        self.last[key] = time.monotonic()
        return True

    def _completions(self):
        return sum(job.operation in ('close', 'finalize') for job in self.jobs.values())

    def _drain_finalizations(self):
        while self.finalizations and self._completions() < 2:
            # Completion is independent of launch capacity, not of an unrelated
            # writer's actual lock. Skip a blocked reservation so other work drains.
            key = next((key for key, (job, _) in self.finalizations.items()
                        if not job.lock or not (
                            any(other.lock == job.lock for other in self.jobs.values()) or
                            any(r.lock == job.lock and r.task_id != job.task_id
                                for r in self.d.running.values()))), None)
            if key is None:
                break
            job, args = self.finalizations.pop(key)
            job.future = self.completion_pool.submit(self._run, 'finalize', job.task_id, args)
            self.jobs[key] = job

    def _run(self, operation, task_id, args):
        from .runner import Daemon
        worker = Daemon(self.d.cfg)
        worker.shutdown_requested = self.d.shutdown_requested
        dialogs = []
        worker.dialogs.show = dialogs.append
        operation_id = operations.begin(worker.conn, task_id, operation)
        try:
            if task_id is not None:
                db.event(worker.conn, task_id, 'operation_started', {'operation': operation})
            if operation == 'launch':
                task = db.get(worker.conn, task_id)
                if args and worker.lock_for(task) != args[0]:
                    operations.finish(worker.conn, operation_id, 'done', {'deferred': 'admission lock changed'})
                    return None, dialogs
                from . import coordination, delegation
                gate = coordination.launch_gate(worker.conn, task)
                if gate == 'wait':
                    operations.finish(worker.conn, operation_id, 'done', {'deferred': 'dependency admitted before setup'})
                    return None, dialogs
                if gate:
                    worker.close(task_id, 'blocked', summary=gate)
                    operations.finish(worker.conn, operation_id, 'done')
                    return None, dialogs
                task = delegation.before_launch(worker.conn, task)
                task = coordination.before_launch(worker.cfg, worker.conn, task)
                worker.launch(task, worker.cfg.workspace(task['workspace']))
            elif operation == 'finalize':
                worker.finalize(db.get(worker.conn, task_id), *args[0], **args[1])
            elif operation == 'close':
                status, summary, error, report = args
                if db.get(worker.conn, task_id)['status'] == 'cancel_requested':
                    status = 'cancelled'
                worker.close(task_id, status, summary, error, report)
            elif operation == 'review':
                worker.automerge.poll()
            elif operation == 'documents':
                worker.integrate_docs()
            elif operation == 'notifications':
                worker.deliver_progress()
            elif operation == 'staging':
                worker.reclaim_staging()
            elif operation == 'knowledge':
                done = note_digest.maintain(worker.cfg, worker.conn)
                if done.get('alert'):
                    from .runner import notify
                    notify(worker.cfg, 'Echo working notes', done['alert'])
            elif operation == 'quota':
                from .reviewer_routing import refresh
                refresh(worker.conn, worker.cfg)
            else:
                raise ValueError('unknown scheduler operation')
            if task_id is not None:
                db.event(worker.conn, task_id, 'operation_completed', {'operation': operation})
            operations.finish(worker.conn, operation_id, 'done')
            return worker.running.get(task_id), dialogs
        except Exception as error:
            running = worker.running.get(task_id)
            try:
                operations.finish(worker.conn, operation_id, 'failed', {'error': str(error)[:1000]})
                if task_id is not None:
                    # An unknown partially completed operation is not safe to retry.
                    db.update(worker.conn, task_id, status='cancel_requested' if running else 'needs_decision',
                              hold=f'{operation} failed; reconciliation required: {error}'[:2000],
                              error=f'{operation} worker failed: {error}'[:2000])
                    db.event(worker.conn, task_id, 'operation_failed', {'operation': operation, 'error': str(error)})
            except Exception:
                if not running:
                    raise
                # Even failure of the failure journal must not drop ownership.
                logging.getLogger('echod').exception('could not journal failed launch for task %s', task_id)
                running.deadline = time.time()
            if running:
                return running, dialogs
            raise
        finally:
            worker.conn.close()

    def collect(self):
        for key, job in list(self.jobs.items()):
            if not job.future.done():
                continue
            del self.jobs[key]
            try:
                running, dialogs = job.future.result()
                if running:
                    self.d.running[running.task_id] = running
                for aid in dialogs:
                    self.d.dialogs.show(aid)
            except Exception:
                logging.getLogger('echod').exception('%s worker failed', job.operation)
        self._drain_finalizations()

    def active_tasks(self):
        return ([job for job in self.jobs.values() if job.task_id is not None]
                + [job for job, _ in self.finalizations.values()])

    def periodic(self, key, operation, interval):
        conn = self.d.conn
        if operation == 'review' and (not self.d.automerge.enabled or not conn.execute(
                "SELECT 1 FROM merges WHERE state IN ('new','quota_wait','reviewing','fixing','checks','authorization') LIMIT 1").fetchone()):
            return
        if operation == 'documents' and (not self.d.cfg.raw.get('coordination', {}).get('integrate_docs', True) or not (
                conn.execute("SELECT 1 FROM doc_updates WHERE status IN ('staged','ready') AND doc NOT IN "
                             "(SELECT doc FROM doc_access_blocks) LIMIT 1").fetchone() or
                conn.execute("SELECT 1 FROM doc_writes WHERE state='prepared' AND doc NOT IN "
                             "(SELECT doc FROM doc_access_blocks) LIMIT 1").fetchone())):
            return
        if operation == 'notifications' and not conn.execute(
                "SELECT 1 FROM progress_reports r WHERE NOT EXISTS (SELECT 1 FROM events e WHERE "
                "e.task_id=r.task_id AND e.kind='progress_notice' AND e.detail=CAST(r.interval_number AS TEXT)) LIMIT 1").fetchone():
            return
        if operation == 'staging' and not any(self.d.cfg.workspace(n).get('library_cleanup') is True
                                              for n in self.d.cfg.raw['workspaces']):
            return
        if time.monotonic() - self.last.get(key, float('-inf')) >= interval:
            self.submit(key, operation)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=False)
        while self.finalizations:
            self.collect()
            if not self._completions():
                # A still-running agent owns the remaining lock. Its reservation
                # and the exited tasks' running rows survive for the next daemon;
                # graceful shutdown must not wait for that agent's whole run.
                break
            if self.finalizations:
                time.sleep(.01)
        self.completion_pool.shutdown(wait=True, cancel_futures=False)
        self.collect()
