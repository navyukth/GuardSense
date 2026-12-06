"""LLM job scheduler. One request at a time (OLLAMA_NUM_PARALLEL=1 friendly), priorities,
coalescing, retries with backoff, and - in the `swap` profile - explicit unload/load of models so
only one ever sits on the 4 GB GPU. Never in the real-time path: alerts don't wait for it."""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from agent.llm import LLMUnavailable

logger = logging.getLogger("guardsense.scheduler")

INTERACTIVE, VLM, INVESTIGATE, DIGEST = 0, 1, 2, 3
PRIORITY_NAMES = {INTERACTIVE: "interactive", VLM: "vlm", INVESTIGATE: "investigate", DIGEST: "digest"}


@dataclass
class Job:
    kind: str
    priority: int
    model: str
    run: object                      # async callable() -> result
    visit_id: str | None = None
    coalesce_key: str | None = None
    max_attempts: int = 3
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: float = field(default_factory=time.time)
    future: asyncio.Future = None
    attempts: int = 0
    started_at: float | None = None
    swap_ms: int | None = None


class Scheduler:
    def __init__(self, settings, llm, recorder=None, visits_active=lambda: False, sleep=asyncio.sleep,
                 retry_backoff=(1.0, 4.0)):
        self.s, self.llm = settings, llm
        self.recorder = recorder
        self.visits_active = visits_active
        self._sleep = sleep
        self.retry_backoff = retry_backoff
        self.pending: list[Job] = []
        self.loaded_model = None
        self.current: Job | None = None
        self.swaps = []                 # recent (from, to, ms)
        self._wake = asyncio.Event()
        self._task = None
        self.stats = {"done": 0, "failed": 0, "coalesced": 0}


    def start(self):
        self._task = asyncio.create_task(self._worker())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


    def submit(self, kind, priority, model, run, *, visit_id=None, coalesce_key=None, max_attempts=None):
        """Returns an awaitable future for the job's result. A pending job with the same
        coalesce_key is replaced by the newer work instead of queueing another."""
        if coalesce_key:
            for job in self.pending:
                if job.coalesce_key == coalesce_key:
                    job.run, job.created_at = run, time.time()
                    self.stats["coalesced"] += 1
                    return job.future
        job = Job(kind, priority, model, run, visit_id, coalesce_key,
                  max_attempts=max_attempts or (1 if priority == INTERACTIVE else 3))
        job.future = asyncio.get_running_loop().create_future()
        self.pending.append(job)
        self._record(job, "queued")
        self._wake.set()
        return job.future

    def pending_for(self, visit_id, kind=None):
        return [j for j in self.pending if j.visit_id == visit_id and (kind is None or j.kind == kind)]

    def snapshot(self):
        return {"profile": self.s.model_profile, "loaded_model": self.loaded_model,
                "queued": [{"id": j.id, "kind": j.kind, "priority": PRIORITY_NAMES[j.priority], "visit_id": j.visit_id}
                           for j in self.pending],
                "running": self.current.kind if self.current else None, "recent_swaps": self.swaps[-5:],
                "swapping": getattr(self, "_swapping", False), **self.stats}


    def _pick(self):
        if not self.pending:
            return None
        ranked = sorted(self.pending, key=lambda j: (j.priority, j.created_at))
        if self.s.model_profile != "swap":
            return ranked[0]

        if ranked[0].priority == INTERACTIVE:
            return ranked[0]
        if self.visits_active():
            # a visit is in progress: the VLM stays loaded, text-only work waits
            ranked = [j for j in ranked if j.model == self.s.vlm_model]
            return ranked[0] if ranked else None
        # nothing urgent: serve everything for the loaded model before paying for a swap
        same = [j for j in ranked if j.model == self.loaded_model]
        return same[0] if same else ranked[0]


    async def _worker(self):
        while True:
            job = self._pick()
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)   # re-check: visits may have ended
                except asyncio.TimeoutError:
                    pass
                continue
            self.pending.remove(job)
            await self._execute(job)
            if job.priority == INTERACTIVE:
                await self._restore_resident()

    async def _execute(self, job):
        self.current = job
        job.started_at = time.time()
        try:
            while True:
                job.attempts += 1
                try:
                    job.swap_ms = await self._ensure_model(job.model)
                    self._record(job, "running")
                    result = await job.run()
                    break
                except LLMUnavailable as e:
                    if job.attempts >= job.max_attempts:
                        raise
                    delay = self.retry_backoff[min(job.attempts - 1, len(self.retry_backoff) - 1)]
                    logger.warning("job %s failed (%s), retry %d in %.1fs", job.kind, e, job.attempts, delay)
                    await self._sleep(delay)
            self.stats["done"] += 1
            self._record(job, "done")
            if not job.future.done():
                job.future.set_result(result)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.stats["failed"] += 1
            self._record(job, "failed", error=f"{type(e).__name__}: {e}")
            if not job.future.done():
                job.future.set_exception(e)
        finally:
            self.current = None


    async def _ensure_model(self, model):
        if self.s.model_profile != "swap":
            self.loaded_model = model
            return None
        if self.loaded_model == model:
            return None
        t0 = time.time()
        self._swapping = True
        try:
            old = self.loaded_model
            if old:
                await self.llm.unload(old)
                for _ in range(60):  # wait until Ollama no longer lists it
                    if old not in [m["name"] for m in await self.llm.ps()]:
                        break
                    await self._sleep(0.5)
            await self.llm.load(model)
            self.loaded_model = model
        finally:
            self._swapping = False
        ms = int((time.time() - t0) * 1000)
        self.swaps.append({"from": old, "to": model, "ms": ms, "at": time.time()})
        return ms

    async def _restore_resident(self):
        """After an interactive text job in `swap` mode, put the VLM back right away if it is needed."""
        if (self.s.model_profile == "swap" and self.loaded_model != self.s.vlm_model
                and (self.visits_active() or any(j.model == self.s.vlm_model for j in self.pending))):
            try:
                await self._ensure_model(self.s.vlm_model)
            except LLMUnavailable:
                pass

    def _record(self, job, status, error=None):
        if not self.recorder:
            return
        row = {"id": job.id, "kind": job.kind, "priority": job.priority, "model": job.model,
               "visit_id": job.visit_id, "status": status, "created_at": job.created_at,
               "started_at": job.started_at, "finished_at": time.time() if status in ("done", "failed") else None,
               "error": error, "swap_ms": job.swap_ms}
        task = asyncio.create_task(self._safe_record(row))
        task.add_done_callback(lambda t: None)

    async def _safe_record(self, row):
        try:
            await self.recorder(row)
        except Exception as e:  # metrics must never break the queue
            logger.debug("job record failed: %s", e)
