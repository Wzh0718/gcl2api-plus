"""Bounded observation of an upstream attempt after its foreground deadline.

The producer owns admission and cleanup in the same task for its entire life.
A foreground timeout transfers observation, not the credential lease, to the
managed task registry. No second upstream request is created by this module.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar, copy_context

from log import log
from src.antigravity_ttft import FirstOutputTimeoutError
from src.task_manager import task_manager

LATE_RESPONSE_MAX_SECONDS = 60.0  # Absolute upper bound from the first send.
MAX_LATE_RESPONSES = 64          # Per worker; active tasks still hold fleet slots.
_pending: set[asyncio.Task] = set()
current_observation: ContextVar[Observation | None] = ContextVar('late_response', default=None)


def is_detached() -> bool:
    state = current_observation.get()
    return bool(state and state.detached)


class Observation:
    def __init__(self):
        self.changed = asyncio.Event()
        self.deadline = None
        self.started = None
        self.model = None
        self.target = None
        self.committed = False
        self.detached = False
        self.context = copy_context()
        self.task = None
        self.cancel_handle = None

    def arm(self, deadline, model, target):
        if self.started is None:
            self.started = asyncio.get_running_loop().time()
        self.deadline, self.model, self.target = deadline, model, target
        self.committed = False
        self.changed.set()

    def commit(self):
        self.committed = True
        self.changed.set()

    def spawn(self, factory):
        async def run():
            token = current_observation.set(self)
            try:
                return await factory()
            finally:
                current_observation.reset(token)
                self.changed.set()
        self.task = asyncio.create_task(run(), name='gemini-observed-attempt', context=self.context)
        self.task.add_done_callback(lambda _: self.changed.set())

    async def cancel(self):
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    def _finished(self, task):
        _pending.discard(task)
        if self.cancel_handle:
            self.cancel_handle.cancel()
        if not task.cancelled() and task.exception():
            log.warning(f'[LATE RESPONSE] observer failed: {type(task.exception()).__name__}')

    async def detach(self):
        if self.task.done():
            return False
        if len(_pending) >= MAX_LATE_RESPONSES:
            log.warning('[LATE RESPONSE] observer capacity reached; cancelling upstream')
            await self.cancel()
        else:
            self.detached = True
            # Late stages must not alter the winning request's final timing/bill.
            from src.request_timing import request_timing
            self.context.run(request_timing.set, None)
            _pending.add(self.task)
            task_manager.register_task(self.task, 'gemini-late-response')
            self.task.add_done_callback(self._finished)
            remaining = max(0.0, self.started + LATE_RESPONSE_MAX_SECONDS - asyncio.get_running_loop().time())
            def expire():
                log.info(f'[LATE RESPONSE] observation deadline reached: model={self.model}')
                self.task.cancel()
            self.cancel_handle = asyncio.get_running_loop().call_later(remaining, expire)
            log.info(f'[LATE RESPONSE] foreground fallback; observing model={self.model}')
        error = FirstOutputTimeoutError(self.target)
        error.model = self.model
        raise error

    async def wait(self):
        self.changed.clear()
        if self.task.done():
            return
        remaining = None
        if self.deadline is not None and not self.committed:
            remaining = max(0.0, self.deadline - asyncio.get_running_loop().time())
        try:
            async with asyncio.timeout(remaining):
                await self.changed.wait()
        except TimeoutError:
            # Resolve completion/first-output races before detaching.
            if not self.task.done() and not self.committed:
                await self.detach()


async def observed_request(factory):
    state = Observation()
    state.spawn(factory)
    try:
        while not state.task.done():
            await state.wait()
        return state.task.result()
    finally:
        if not state.detached:
            await state.cancel()


async def observed_stream(factory):
    state = Observation()
    queue = asyncio.Queue(maxsize=1)
    consumed = asyncio.Event()
    async def produce():
        stream = factory()
        try:
            async for item in stream:
                if not state.detached:
                    state.commit()
                    consumed.clear()
                    await queue.put(item)
                    state.changed.set()
                    # Preserve async-generator backpressure: do not start final
                    # usage persistence while the consumer still owns this item.
                    await consumed.wait()
        finally:
            await stream.aclose()
    state.spawn(produce)
    try:
        while True:
            if not queue.empty():
                yield queue.get_nowait()
                consumed.set()
            elif state.task.done():
                state.task.result()
                return
            else:
                await state.wait()
    finally:
        if not state.detached:
            await state.cancel()
