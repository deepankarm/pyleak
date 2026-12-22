"""One stall monitor per event loop, shared by every blocking-detection scope on it.

A heartbeat on the loop measures how late it runs; a sampler thread records the
loop thread's stack while a heartbeat is overdue. Each scope applies its own
threshold and attribution to the stalls the monitor reports.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import gc
import itertools
import logging
import os
import selectors
import sys
import sysconfig
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Optional

_logger = logging.getLogger(__name__)

# Tokens of the scopes whose context the current task or callback runs in.
# Tasks and callbacks inherit a copy when they are created, so a block can be
# traced back to the scope that (transitively) started the blocking code.
active_scopes: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "pyleak_active_block_scopes", default=frozenset()
)
# Tokens are never reused, so a stale token can't be mistaken for a new scope.
_scope_tokens = itertools.count(1)

_pyleak_dir = os.path.dirname(os.path.abspath(__file__)) + os.sep
_asyncio_dir = os.path.dirname(asyncio.__file__) + os.sep
_selectors_file = selectors.__file__
_paths = sysconfig.get_paths()
_stdlib_dirs = tuple({_paths["stdlib"] + os.sep, _paths["platstdlib"] + os.sep})
_site_dirs = tuple({_paths["purelib"] + os.sep, _paths["platlib"] + os.sep})
_HANDLE_RUN_CODE = asyncio.events.Handle._run.__code__
# Before 3.12 a C task's context is not readable, and there are no eager tasks.
_CAN_READ_TASK_CONTEXT = sys.version_info >= (3, 12)


def new_scope_token() -> int:
    return next(_scope_tokens)


def is_pyleak(filename: str) -> bool:
    return filename.startswith(_pyleak_dir)


def is_stdlib(filename: str) -> bool:
    if filename.startswith("<frozen"):
        return True
    # Some layouts (Docker python images, conda) put site-packages inside the
    # stdlib directory; installed packages are not stdlib.
    if filename.startswith(_site_dirs) or os.sep + "site-packages" + os.sep in filename:
        return False
    if os.sep + "dist-packages" + os.sep in filename:
        return False
    return filename.startswith(_stdlib_dirs)


def _trio_core_dir() -> Optional[str]:
    trio = sys.modules.get("trio")
    if trio is None:
        return None
    return os.path.join(os.path.dirname(trio.__file__), "_core") + os.sep


def _is_loop_internal(filename: str) -> bool:
    if filename.startswith((_asyncio_dir, _pyleak_dir)):
        return True
    trio_core = _trio_core_dir()
    return bool(trio_core and filename.startswith(trio_core))


def _is_idle(frames_innermost_first: list) -> bool:
    """True when the loop thread is the loop itself (waiting) or pyleak, not user code.

    A selector wait counts as idle only when the loop made it; user code
    waiting in selectors (subprocess.run, for example) is a real block.
    """
    i = 0
    while (
        i < len(frames_innermost_first)
        and frames_innermost_first[i][0].co_filename == _selectors_file
    ):
        i += 1
    if i == len(frames_innermost_first):
        return True
    return _is_loop_internal(frames_innermost_first[i][0].co_filename)


@dataclass
class Sample:
    frames: tuple  # ((code, lineno), ...), outermost first
    owners: Optional[frozenset]
    first_at: float
    count: int = 0

    def stack(self, depth: Optional[int] = None) -> traceback.StackSummary:
        frames = self.frames if depth is None else self.frames[:depth]
        return traceback.StackSummary.from_list(
            [
                traceback.FrameSummary(
                    code.co_filename, lineno, code.co_name, lookup_line=False
                )
                for code, lineno in frames
            ]
        )


def _common_depth(frame_lists: list) -> int:
    depth = 0
    for level in zip(*frame_lists):
        code = level[0][0]
        if any(frame[0] is not code for frame in level):
            break
        depth += 1
    return depth


@dataclass
class Stall:
    samples: dict = field(default_factory=dict)
    total: int = 0
    # When the loop was last seen stopped (not running) during the interval.
    # Time before it is not a block. It is within a tick of the resume, since
    # the sampler checks every tick while the heartbeat is overdue.
    paused_seen_at: Optional[float] = None
    # When the picked stack was first sampled.
    picked_since: Optional[float] = None
    _picked: Any = None

    def pick(self) -> tuple[Optional[traceback.StackSummary], Optional[frozenset]]:
        """The stack that dominated the stall and the scopes that own it.

        A stack seen only once may be whatever ran right after the stall ended
        (for instance when the GIL was held and the sampler could not run), so
        neither it nor its owner is trusted.
        """
        if self._picked is None:
            self._picked = self._pick()
        return self._picked

    def _pick(self):
        samples = list(self.samples.values())
        if self.total < 2 or not samples:
            return None, None
        owner_sets = {sample.owners for sample in samples}
        owners = owner_sets.pop() if len(owner_sets) == 1 else None
        best = max(samples, key=lambda sample: sample.count)
        if best.count >= 2:
            self.picked_since = best.first_at
            return best.stack(), best.owners
        self.picked_since = min(sample.first_at for sample in samples)
        # The stack kept changing (CPU-bound code walking through functions):
        # report the call path every sample shared, if it reaches past the loop.
        depth = _common_depth([sample.frames for sample in samples])
        last = samples[-1]
        if depth and not _is_loop_internal(last.frames[depth - 1][0].co_filename):
            return last.stack(depth), owners
        return None, owners


class GcPauses:
    """Recent garbage collection pauses, recorded while any monitor runs.

    A collection holds the GIL, so it stalls the loop no matter which thread
    triggered it. Those stalls aren't caused by the code being monitored.
    """

    def __init__(self):
        self.pauses: collections.deque = collections.deque(maxlen=1024)
        self._started: Optional[float] = None
        self._users = 0
        self._lock = threading.Lock()

    def _callback(self, phase: str, info: dict) -> None:
        if phase == "start":
            self._started = time.perf_counter()
        elif self._started is not None:
            self.pauses.append((self._started, time.perf_counter()))
            self._started = None

    def acquire(self) -> None:
        with self._lock:
            self._users += 1
            if self._users == 1:
                self._started = None
                gc.callbacks.append(self._callback)

    def release(self) -> None:
        with self._lock:
            self._users -= 1
            if self._users == 0:
                if self._callback in gc.callbacks:
                    gc.callbacks.remove(self._callback)
                self.pauses.clear()

    def time_within(self, start: float, end: float) -> float:
        """Total collection time between `start` and `end`."""
        # Read before `pauses`, so a collection finishing in between isn't missed.
        # After one in another thread, the loop can run before it is recorded.
        unfinished = self._started
        for _ in range(3):
            try:
                pauses = list(self.pauses)
                break
            except RuntimeError:  # appended to by a collection mid-copy
                continue
        else:
            return 0.0
        if unfinished is not None and all(begin != unfinished for begin, _ in pauses):
            pauses.append((unfinished, end))
        return sum(
            max(0.0, min(stop, end) - max(begin, start))
            for begin, stop in pauses
            if stop > start
        )


gc_pauses = GcPauses()


class LoopMonitor:
    _monitors: dict = {}
    _monitors_lock = threading.Lock()

    @classmethod
    def acquire(cls, scope) -> "LoopMonitor":
        """Register `scope` with the monitor of the running loop. Loop thread only."""
        if scope.async_library == "trio":
            import trio

            key = trio.lowlevel.current_trio_token()
        else:
            key = asyncio.get_running_loop()
        with cls._monitors_lock:
            monitor = cls._monitors.get(key)
            if monitor is None:
                monitor = cls._monitors[key] = cls(key, scope.async_library)
        monitor._add(scope)
        return monitor

    def __init__(self, key, async_library: str):
        self.key = key
        self.async_library = async_library
        self.loop_thread_id = threading.get_ident()
        self.scopes: list = []
        # Exit times of scopes that left recently: they still own stalls that
        # started before they exited.
        self.exited_at: dict = {}
        self.tick = 0.01
        self.sample_after = 0.1
        self.due = 0.0
        self.stall = Stall()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.running = False
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.beat_handle: Optional[asyncio.TimerHandle] = None
        self.trio_token = None
        self.trio_cancel_scope = None
        self.thread: Optional[threading.Thread] = None
        self._tracking_gc = False

    def _add(self, scope) -> None:
        self.scopes.append(scope)
        self._retune()
        if not self.running:
            self._start()

    def remove(self, scope) -> None:
        """Unregister `scope`; the last one out stops the monitor. Loop thread only."""
        if scope in self.scopes:
            self.scopes.remove(scope)
            self.exited_at[scope.token] = time.perf_counter()
        if self.scopes:
            self._retune()
            return
        self._stop()
        self._forget()

    def owns(self, token: int, block_seen_at: float) -> bool:
        """Whether the scope `token` was active when a block was first sampled."""
        if any(scope.token == token for scope in self.scopes):
            return True
        return self.exited_at.get(token, float("-inf")) >= block_seen_at

    def snapshot(self) -> tuple[float, Stall]:
        """The open interval's due time and samples, for a scope exiting mid-interval."""
        with self.lock:
            stall = Stall(
                samples=dict(self.stall.samples),
                total=self.stall.total,
                paused_seen_at=self.stall.paused_seen_at,
            )
        return self.due, stall

    def _retune(self) -> None:
        self.tick = min(scope.tick for scope in self.scopes)
        self.sample_after = min(scope.threshold for scope in self.scopes) / 2

    def _start(self) -> None:
        self.running = True
        gc_pauses.acquire()
        self._tracking_gc = True
        self.due = time.perf_counter() + self.tick
        if self.async_library == "trio":
            import trio

            self.trio_token = self.key
            self.trio_cancel_scope = trio.CancelScope()
            trio.lowlevel.spawn_system_task(self._trio_heartbeat)
        else:
            self.loop = self.key
            self.beat_handle = self.loop.call_later(self.tick, self._asyncio_beat)
        self.thread = threading.Thread(
            target=self._sample_loop, name="pyleak-loop-monitor", daemon=True
        )
        self.thread.start()

    def _stop(self) -> None:
        self.running = False
        self.stop_event.set()
        if self.beat_handle is not None:
            self.beat_handle.cancel()
        if self.trio_cancel_scope is not None:
            self.trio_cancel_scope.cancel()
        if self.thread is not None:
            self.thread.join(timeout=1.0)

    def _forget(self) -> None:
        if self._tracking_gc:
            self._tracking_gc = False
            gc_pauses.release()
        with self._monitors_lock:
            if self._monitors.get(self.key) is self:
                del self._monitors[self.key]

    def _asyncio_beat(self) -> None:
        try:
            self._end_interval(time.perf_counter())
        finally:
            if self.running:
                self.beat_handle = self.loop.call_later(self.tick, self._asyncio_beat)

    async def _trio_heartbeat(self) -> None:
        import trio

        with self.trio_cancel_scope:
            while self.running:
                await trio.sleep(self.tick)
                self._end_interval(time.perf_counter())

    def _end_interval(self, now: float) -> None:
        due = self.due
        self.due = now + self.tick
        with self.lock:
            stall, self.stall = self.stall, Stall()
        for scope in list(self.scopes):
            scope.on_interval(now, due, stall)
        if self.exited_at:
            # Later intervals start after now, so these exits can't own them.
            self.exited_at = {t: at for t, at in self.exited_at.items() if at >= now}

    def _sample_loop(self) -> None:
        wait = self.tick
        while not self.stop_event.wait(wait):
            overdue = time.perf_counter() - self.due
            if overdue <= self.sample_after:
                # Healthy loop: sleep until a stall could first need sampling.
                wait = max(self.sample_after - overdue, self.tick)
                continue
            wait = self.tick
            if self._loop_is_gone(overdue):
                self._forget()
                break
            try:
                self._take_sample()
            except Exception as e:
                _logger.debug(f"Failed to sample loop thread stack: {e}")

    def _loop_is_gone(self, overdue: float) -> bool:
        if self.loop is not None:
            return self.loop.is_closed()
        if self.trio_token is not None and overdue > max(1.0, 10 * self.sample_after):
            try:
                self.trio_token.run_sync_soon(lambda: None)
            except RuntimeError:  # trio.RunFinishedError
                return True
        return False

    def _take_sample(self) -> None:
        if self.loop is not None:
            if not self.loop.is_running():
                # Nothing runs on a stopped loop, so this time is not a block.
                with self.lock:
                    self.stall.paused_seen_at = time.perf_counter()
                    self.stall.samples.clear()
                    self.stall.total = 0
                return
        frame = sys._current_frames().get(self.loop_thread_id)
        if frame is None:
            return

        # Read everything from the live frames in one pass: they can change as
        # soon as this thread gives up the GIL.
        frames = []
        dispatch_context = None
        found_dispatch = False
        f = frame
        while f is not None:
            code = f.f_code
            frames.append((code, f.f_lineno))
            if not found_dispatch:
                if code is _HANDLE_RUN_CODE:
                    found_dispatch = True
                    handle = f.f_locals.get("self")
                    dispatch_context = getattr(handle, "_context", None)
                elif code.co_name == "unrolled_run" and "trio" in code.co_filename:
                    found_dispatch = True
                    task = f.f_locals.get("task")
                    dispatch_context = getattr(task, "context", None)
            f = f.f_back
        if _is_idle(frames):
            return
        context = self._current_task_context() or dispatch_context
        owners = (
            context.get(active_scopes, frozenset()) if context is not None else None
        )

        key = tuple(reversed(frames))
        now = time.perf_counter()
        with self.lock:
            stall = self.stall
            stall.total += 1
            sample = stall.samples.get(key)
            if sample is None:
                sample = stall.samples[key] = Sample(
                    frames=key, owners=owners, first_at=now
                )
            sample.count += 1

    def _current_task_context(self) -> Optional[contextvars.Context]:
        # The running task's own context is right even for an eager task's first
        # step, which runs inside its creator's callback.
        if not _CAN_READ_TASK_CONTEXT or self.loop is None:
            return None
        try:
            task = asyncio.current_task(self.loop)
        except Exception:
            return None
        get_context = getattr(task, "get_context", None)
        return get_context() if get_context is not None else None
