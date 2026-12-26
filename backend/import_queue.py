"""Schedule one playlist at a time across the existing download workers."""

import asyncio
from collections import deque
from dataclasses import dataclass
from math import ceil


@dataclass(eq=False)
class ImportBatch:
    tasks: deque
    weight: int
    high: bool
    concurrency: int
    user_id: int | None
    label: str
    running: int = 0

    @property
    def remaining(self):
        return len(self.tasks) + self.running


class ImportQueue:
    def __init__(self, workers, small_limit=10, high_burst=5):
        self.workers = workers
        self.small_limit = small_limit
        self.high_burst = high_burst
        self.active = None
        self._high = deque()
        self._normal = deque()
        self._consecutive_high = 0
        self._large_turn = 0
        self._changed = asyncio.Event()

    def submit(self, tasks, *, user_id=None, label="Импорт", ordered=False):
        pending = deque(tasks)
        if not pending:
            raise ValueError("An import must contain at least one task")
        batch = ImportBatch(pending, len(pending), len(pending) <= self.small_limit,
                            1 if ordered else self.workers, user_id, label)
        (self._high if batch.high else self._normal).append(batch)
        self._changed.set()
        return batch

    def put_nowait(self, task):
        label = "Повтор sweeper" if "sweeper_retry" in task else "Синхронизация"
        self.submit([task], user_id=task.get("user_id"), label=label)

    async def put(self, task):
        self.put_nowait(task)

    def _select_batch(self):
        if self._high and (not self._normal or self._consecutive_high < self.high_burst):
            self.active = self._high.popleft()
        elif self._normal:
            self.active = self._normal.popleft()
            self._large_turn = self.workers if self._high else 0
            self._consecutive_high = 0

    def get_nowait(self):
        if self.active and not self.active.high and self._high and not self._large_turn:
            if self.active.running:
                raise asyncio.QueueEmpty
            self._normal.appendleft(self.active)
            self.active = None
        if self.active is None:
            self._select_batch()
        batch = self.active
        if not batch or not batch.tasks or batch.running >= batch.concurrency:
            raise asyncio.QueueEmpty
        batch.running += 1
        if not batch.high and self._large_turn:
            self._large_turn -= 1
        return batch.tasks.popleft()

    async def get(self):
        while True:
            try:
                return self.get_nowait()
            except asyncio.QueueEmpty:
                self._changed.clear()
                await self._changed.wait()

    def task_done(self):
        batch = self.active
        if batch is None or not batch.running:
            raise ValueError("task_done called without a running task")
        batch.running -= 1
        if not batch.remaining:
            if batch.high:
                self._consecutive_high += 1
            self.active = None
            self._large_turn = 0
        self._changed.set()

    def snapshot(self):
        high, normal = list(self._high), list(self._normal)
        active = [self.active] if self.active else []
        streak = self._consecutive_high + int(bool(self.active and self.active.high))
        # A large import can reappear between later groups of high-priority imports.
        if high and normal and (not self.active or self.active.high):
            after = max(0, self.high_burst - streak)
            if after < len(high):
                high.insert(after, normal.pop(0))
        return active + high + normal

    def estimate(self, batch):
        ordered = self.snapshot()
        position = ordered.index(batch) + 1
        ahead = ordered[:position - 1]
        work = batch.remaining + sum(
            min(item.remaining, self.workers) if batch.high and not item.high else item.remaining
            for item in ahead
        )
        return position, max(2, ceil(work * 5.25 / 60))
