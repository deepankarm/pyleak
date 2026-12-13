"""
Event Loop Block Detector with Stack Trace Support

Detect when the asyncio event loop is blocked by synchronous operations
and capture stack traces showing exactly what's blocking.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import inspect
import logging
import os
import selectors
import sys
import sysconfig
import threading
import time
import traceback
from dataclasses import dataclass, field
from types import FrameType
from typing import Any, Optional

from pyleak.base import (
    LeakAction,
    LeakError,
    _BaseLeakContextManager,
    _BaseLeakDetector,
)
from pyleak.utils import CallerContext, find_my_caller, setup_logger

_logger = setup_logger(__name__)
_this_file_path = os.path.abspath(__file__)
_pyleak_dir = os.path.dirname(_this_file_path)

# Ids of the detectors whose context the current task or callback runs in.
# Tasks and callbacks inherit a copy of this when they are created, so a block
# can be traced back to the context that (transitively) started its code.
_active_detectors: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "pyleak_active_block_detectors", default=frozenset()
)

_MINE = "mine"
_OTHER = "other"
_UNOWNED = "unowned"

_HANDLE_RUN_CODE = asyncio.events.Handle._run.__code__
_asyncio_dir = os.path.dirname(asyncio.__file__)
_selectors_file = selectors.__file__
_stdlib_dirs = tuple(
    {sysconfig.get_paths()["stdlib"], sysconfig.get_paths()["platstdlib"]}
)


def _trio_core_dir() -> str | None:
    trio = sys.modules.get("trio")
    return os.path.join(os.path.dirname(trio.__file__), "_core") if trio else None


def _is_loop_internal(filename: str) -> bool:
    """True for frames of the event loop itself or of pyleak.

    A stall whose innermost frame is one of these is the loop waiting (or
    pyleak's own heartbeat), not user code blocking it.
    """
    if filename == _selectors_file or filename.startswith((_asyncio_dir, _pyleak_dir)):
        return True
    trio_core = _trio_core_dir()
    return bool(trio_core and filename.startswith(trio_core))


def _is_stdlib(filename: str) -> bool:
    return filename.startswith(_stdlib_dirs) or filename.startswith("<frozen")


@dataclass
class _StackSample:
    stack: traceback.StackSummary
    owner: str
    count: int = 0


@dataclass
class _Stall:
    samples: dict = field(default_factory=dict)


@dataclass
class EventLoopBlock:
    """Information about an event loop blocking event."""

    block_id: int
    duration: float
    threshold: float
    timestamp: float
    blocking_stack: list[traceback.FrameSummary] | None = None

    def format_blocking_stack(self) -> str:
        """Format the blocking stack trace as a string."""
        if not self.blocking_stack:
            return "No blocking stack available"

        return "".join(traceback.format_list(self.blocking_stack))

    def __str__(self) -> str:
        """String representation of the blocking event."""
        lines = [
            f"Event Loop Block: block-{self.block_id}",
            f"  Duration: {self.duration:.3f}s (threshold: {self.threshold:.3f}s)",
            f"  Timestamp: {self.timestamp:.3f}",
        ]

        if self.blocking_stack:
            lines.extend(
                [
                    "  Blocking Stack:",
                    "    "
                    + "\n    ".join(self.format_blocking_stack().strip().split("\n")),
                ]
            )
        else:
            lines.append(
                "  Blocking Stack: unavailable (the stack could not be sampled during "
                "the block, typically because C code held the GIL, possibly in "
                "another thread)"
            )

        return "\n".join(lines)


class EventLoopBlockError(LeakError):
    """Raised when event loop blocking is detected and action is set to RAISE."""

    def __init__(self, message: str, blocking_events: list[EventLoopBlock]):
        super().__init__(message)
        self.blocking_events = blocking_events
        self.block_count = len(blocking_events)

    def get_block_summary(self) -> str:
        """Get a summary of all blocking events."""
        return "\n".join(str(block) for block in self.blocking_events)

    def __str__(self) -> str:
        base_msg = super().__str__()
        return f"{base_msg}\n\n{self.get_block_summary()}"


class _ThreadWithException(threading.Thread):
    """Thread that raises an exception when it finishes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exception = None

    def run(self):
        try:
            super().run()
        except Exception as e:
            self.exception = e


class _EventLoopBlockDetector(_BaseLeakDetector):
    """Core event loop blocking detection functionality with stack trace support."""

    def __init__(
        self,
        action: LeakAction = LeakAction.WARN,
        logger: Optional[logging.Logger] = _logger,
        *,
        threshold: float = 0.1,
        check_interval: float = 0.01,
        caller_context: CallerContext | None = None,
        async_library: str = "asyncio",
    ):
        super().__init__(action=action, logger=logger)
        self.threshold = threshold
        self.check_interval = check_interval
        self.caller_context = caller_context
        self.async_library = async_library

        self.monitoring = False
        # The heartbeat period bounds how precisely a stall is measured, so it
        # stays a small fraction of the threshold even when check_interval is coarse.
        self._tick = max(min(check_interval, threshold / 10), 0.001)
        self._last_beat = 0.0
        self._stall = _Stall()
        self._stall_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._beat_handle: Optional[asyncio.TimerHandle] = None
        self._trio_cancel_scope = None
        self._trio_token = None
        self.block_count = 0
        self.total_blocked_time = 0.0
        self.monitor_thread: Optional[_ThreadWithException] = None
        self.main_thread_id = threading.get_ident()
        self.detected_blocks: list[EventLoopBlock] = []

    def _get_resource_name(self, _: Any) -> str:
        """Get block description."""
        return "event loop block"

    def get_running_resources(self, exclude_current: bool = True) -> set[dict]:
        """Get current blocks (returns empty set as we track blocks differently)."""
        return set()

    def _is_resource_active(self, block_info: dict) -> bool:
        """Check if a block is still active (always False as blocks are instantaneous)."""
        return False

    @property
    def leak_error_class(self) -> type:
        """Get the appropriate exception class for event loop blocks."""
        return EventLoopBlockError

    @property
    def resource_type(self) -> str:
        """Get the human-readable name for event loop blocks."""
        return "event loop blocks"

    def _handle_cancel_action(
        self, leaked_resources: list[dict], resource_names: list[str]
    ) -> None:
        """Handle the cancel action for detected blocks (just warn as blocks can't be cancelled)."""
        self.logger.warning(
            f"Cannot cancel event loop blocks: {resource_names}. "
            "Consider using async alternatives to synchronous operations."
        )

    def _matches_caller(self, stack: list[traceback.FrameSummary]) -> bool:
        """Filter the stack to only include frames from the entry call chain."""
        if not self.caller_context or not self.caller_context.files:
            return True

        caller_files = self.caller_context.files
        # If none of the caller files are in the blocking stack, return False
        if not any(frame.filename in caller_files for frame in stack):
            return False

        # Find the last frame from any caller file
        last_caller_frame_idx = next(
            (
                idx
                for idx, frame in reversed(list(enumerate(stack)))
                if frame.filename in caller_files
            ),
            None,
        )
        if last_caller_frame_idx is None:
            return False

        # Check that pyleak code doesn't come after the caller's code
        if any(
            frame.filename == _this_file_path
            for frame in stack[last_caller_frame_idx + 1 :]
        ):
            return False

        return True

    @staticmethod
    def _is_pyleak_own_block(stack: list[traceback.FrameSummary]) -> bool:
        """True when only pyleak and the stdlib run below pyleak's last frame."""
        last_pyleak = next(
            (
                idx
                for idx in range(len(stack) - 1, -1, -1)
                if stack[idx].filename.startswith(_pyleak_dir)
            ),
            None,
        )
        if last_pyleak is None:
            return False
        return all(_is_stdlib(frame.filename) for frame in stack[last_pyleak + 1 :])

    def start_monitoring(self):
        """Start monitoring the event loop for blocks. Must run on the loop thread."""
        self.monitoring = True
        self._last_beat = time.perf_counter()
        if self.async_library == "trio":
            import trio

            self._trio_token = trio.lowlevel.current_trio_token()
            self._trio_cancel_scope = trio.CancelScope()
            trio.lowlevel.spawn_system_task(self._trio_heartbeat)
        else:
            self._loop = asyncio.get_running_loop()
            self._beat_handle = self._loop.call_later(self._tick, self._asyncio_beat)

        self.monitor_thread = _ThreadWithException(
            target=self._sample_loop, daemon=True
        )
        self.monitor_thread.start()

    def stop_monitoring(self):
        """Stop monitoring the event loop. Must run on the loop thread."""
        if self.monitoring:
            # Close the interval that is still open, so a block running right
            # up to the end of the context is reported.
            self._end_interval(time.perf_counter())
        self.monitoring = False
        self._stop_event.set()
        if self._beat_handle is not None:
            self._beat_handle.cancel()
        if self._trio_cancel_scope is not None:
            self._trio_cancel_scope.cancel()
        if self.monitor_thread:
            self.monitor_thread.join(timeout=self.threshold)
            if self.monitor_thread.exception:
                raise self.monitor_thread.exception

    def _asyncio_beat(self) -> None:
        try:
            self._end_interval(time.perf_counter())
        finally:
            if self.monitoring:
                self._beat_handle = self._loop.call_later(
                    self._tick, self._asyncio_beat
                )

    async def _trio_heartbeat(self) -> None:
        import trio

        with self._trio_cancel_scope:
            while self.monitoring:
                await trio.sleep(self._tick)
                self._end_interval(time.perf_counter())

    def _end_interval(self, now: float) -> None:
        """Runs on the loop thread: measure the gap since the previous beat."""
        lag = now - self._last_beat - self._tick
        self._last_beat = now
        with self._stall_lock:
            stall, self._stall = self._stall, _Stall()
        if lag <= self.threshold:
            return
        try:
            self._report_stall(lag, stall)
        except Exception as e:
            self.logger.error(f"Event loop monitoring error: {e}", exc_info=True)

    def _report_stall(self, duration: float, stall: _Stall) -> None:
        stack, owner = self._attribute(stall)
        if owner == _OTHER:
            return
        if stack is not None:
            if owner == _UNOWNED and not self._matches_caller(stack):
                return
            if self._is_pyleak_own_block(stack):
                return
        self._add_block(duration, stack)

    @staticmethod
    def _attribute(
        stall: _Stall,
    ) -> tuple[traceback.StackSummary | None, str | None]:
        """Pick the stack that dominated a stall and who owns it.

        A stack seen only once may be whatever ran right after the stall ended
        (for instance when the GIL was held and the sampler could not run), so
        it is not trusted as the culprit.
        """
        if not stall.samples:
            return None, None
        best = max(stall.samples.values(), key=lambda sample: sample.count)
        if best.count >= 2:
            return best.stack, best.owner
        if all(sample.owner == _OTHER for sample in stall.samples.values()):
            return None, _OTHER
        return None, None

    def _sample_loop(self) -> None:
        """Monitor thread: sample the loop thread's stack while it is stalled."""
        sample_after = self.threshold / 2
        wait = self._tick
        while not self._stop_event.wait(wait):
            overdue = time.perf_counter() - self._last_beat - self._tick
            if overdue <= sample_after:
                # Healthy loop: sleep until a stall could first need sampling.
                wait = max(sample_after - overdue, self._tick)
                continue
            wait = self._tick
            if self._loop_is_gone(overdue):
                break
            try:
                self._take_sample()
            except Exception as e:
                self.logger.debug(f"Failed to sample loop thread stack: {e}")

    def _loop_is_gone(self, overdue: float) -> bool:
        if self._loop is not None:
            return self._loop.is_closed()
        if self._trio_token is not None and overdue > max(1.0, 5 * self.threshold):
            try:
                self._trio_token.run_sync_soon(lambda: None)
            except RuntimeError:  # trio.RunFinishedError
                return True
        return False

    def _take_sample(self) -> None:
        frame = sys._current_frames().get(self.main_thread_id)
        if frame is None or _is_loop_internal(frame.f_code.co_filename):
            return
        signature = []
        f = frame
        while f is not None:
            signature.append((f.f_code, f.f_lineno))
            f = f.f_back
        signature = tuple(signature)

        with self._stall_lock:
            sample = self._stall.samples.get(signature)
        if sample is None:
            stack = traceback.StackSummary.extract(
                traceback.walk_stack(frame), lookup_lines=False
            )
            stack.reverse()
            sample = _StackSample(stack=stack, owner=self._owner_of(frame))
        with self._stall_lock:
            sample = self._stall.samples.setdefault(signature, sample)
            sample.count += 1

    def _owner_of(self, frame: FrameType) -> str:
        """Which pyleak context the code running in `frame` belongs to."""
        context = None
        f = frame
        while f is not None:
            code = f.f_code
            if code is _HANDLE_RUN_CODE:
                context = getattr(f.f_locals.get("self"), "_context", None)
                break
            if code.co_name == "unrolled_run" and "trio" in code.co_filename:
                context = getattr(f.f_locals.get("task"), "context", None)
                break
            f = f.f_back
        if context is None:
            return _UNOWNED
        owners = context.get(_active_detectors, frozenset())
        if id(self) in owners:
            return _MINE
        return _OTHER if owners else _UNOWNED

    def _add_block(
        self,
        duration: float,
        blocking_stack: list[traceback.FrameSummary] | None = None,
    ) -> None:
        """Record and handle a single blocking event."""
        self.block_count += 1
        self.total_blocked_time += duration
        block_info = EventLoopBlock(
            block_id=self.block_count,
            duration=duration,
            threshold=self.threshold,
            timestamp=time.time(),
            blocking_stack=blocking_stack,
        )
        self.detected_blocks.append(block_info)
        self._handle_single_block(block_info)

    def handle_detected_blocks(self) -> None:
        """Handle all detected blocks at the end of monitoring (similar to handle_leaked_resources)."""
        if not self.detected_blocks:
            return

        message = f"Detected {len(self.detected_blocks)} event loop blocks"
        if self.action == "warn":
            import warnings

            warnings.warn(message, ResourceWarning, stacklevel=3)
            for block_info in self.detected_blocks:
                warnings.warn(str(block_info), ResourceWarning, stacklevel=4)
        elif self.action == "log":
            self.logger.warning(message)
            for block_info in self.detected_blocks:
                self.logger.warning(str(block_info))
        elif self.action == "cancel":
            self.logger.warning(
                f"{message}. Cannot cancel blocking - consider using async alternatives."
            )
            for block_info in self.detected_blocks:
                self.logger.warning(str(block_info))
        elif self.action == "raise":
            raise EventLoopBlockError(message, self.detected_blocks)

    def _handle_single_block(self, block_info: EventLoopBlock) -> None:
        """Handle a single detected block (immediate response)."""
        message = (
            f"Event loop blocked for {block_info.duration:.3f}s "
            f"(threshold: {block_info.threshold:.3f}s)"
        )

        # For immediate response modes, handle right away
        if self.action == "raise":
            # For raise, we accumulate and raise at the end like tasks
            pass  # Will be handled in handle_detected_blocks
        else:
            # For warn/log/cancel, provide immediate feedback
            if self.action == "warn":
                import warnings

                warnings.warn(message, ResourceWarning, stacklevel=5)
            elif self.action == "log":
                self.logger.warning(message)
            elif self.action == "cancel":
                self.logger.warning(
                    f"{message}. Cannot cancel blocking - consider using async alternatives."
                )

    def get_summary(self) -> dict:
        """Get summary of all detected blocks."""
        return {
            "total_blocks": self.block_count,
            "total_blocked_time": self.total_blocked_time,
        }


class _EventLoopBlockContextManager(_BaseLeakContextManager):
    """Context manager that can also be used as a decorator."""

    def __init__(
        self,
        action: LeakAction = LeakAction.WARN,
        logger: Optional[logging.Logger] = _logger,
        *,
        threshold: float = 0.1,
        check_interval: float = 0.01,
        caller_context: CallerContext | None = None,
    ):
        super().__init__(action=action, logger=logger)
        self.threshold = threshold
        self.check_interval = check_interval
        self.caller_context = caller_context
        self._decorated_file: str | None = None

    def _get_caller_context(self) -> CallerContext:
        """Get the caller context."""
        if self.caller_context and self.caller_context.files:
            context = self.caller_context
        else:
            context = find_my_caller()
        if self._decorated_file and context.files:
            # The decorator's wrapper frame sits between the caller and the
            # decorated function, so the function's own file must count too.
            context = dataclasses.replace(
                context, files=set(context.files) | {self._decorated_file}
            )
        return context

    def _for_decorated_call(self, func) -> _EventLoopBlockContextManager:
        """Fresh instance per call, so concurrent calls don't share a detector."""
        cm = _EventLoopBlockContextManager(
            action=self.action,
            logger=self.logger,
            threshold=self.threshold,
            check_interval=self.check_interval,
            caller_context=self.caller_context,
        )
        code = getattr(inspect.unwrap(func), "__code__", None)
        cm._decorated_file = code.co_filename if code else None
        return cm

    def _create_detector(
        self, caller_context: CallerContext
    ) -> _EventLoopBlockDetector:
        """Create an event loop block detector instance."""
        return _EventLoopBlockDetector(
            action=self.action,
            logger=self.logger,
            threshold=self.threshold,
            check_interval=self.check_interval,
            caller_context=caller_context,
            async_library=self._current_async_library(),
        )

    def _wait_for_completion(self) -> None:
        """Wait for monitoring to complete (stop the monitor thread)."""
        pass

    @staticmethod
    def _current_async_library() -> str:
        import sniffio

        return "trio" if sniffio.current_async_library() == "trio" else "asyncio"

    def __enter__(self):
        raise RuntimeError(
            "no_event_loop_blocking must be used as an async context manager "
            "(async with) or as a decorator on an async function"
        )

    def __exit__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        caller_context = self._get_caller_context()
        self.detector = self._create_detector(caller_context)
        self.initial_resources = set()  # Not used for event loop monitoring
        self.logger.debug(f"Starting event loop block monitoring for {caller_context}")
        self._context_token = _active_detectors.set(
            _active_detectors.get() | {id(self.detector)}
        )
        self.detector.start_monitoring()
        return self

    async def __aexit__(self, *args, **kwargs):
        self.detector.stop_monitoring()
        try:
            _active_detectors.reset(self._context_token)
        except ValueError:  # exited from a different context than entered
            _active_detectors.set(_active_detectors.get() - {id(self.detector)})
        self.detector.handle_detected_blocks()
        summary = self.detector.get_summary()
        if summary["total_blocks"] > 0:
            self.logger.warning(
                f"Event loop monitoring summary: {summary['total_blocks']} block(s), "
                f"{summary['total_blocked_time']:.2f}s total blocked time"
            )
        else:
            self.logger.debug("No event loop blocks detected")

    def __call__(self, func):
        """Allow this context manager to be used as a decorator."""
        import functools

        if not inspect.iscoroutinefunction(func):
            raise ValueError(
                "no_event_loop_blocking can only be used with async functions"
            )

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            cm = self._for_decorated_call(func)
            async with cm:
                self.detector = cm.detector  # keep `.detector` readable as before
                return await func(*args, **kwargs)

        return wrapper


def no_event_loop_blocking(
    action: LeakAction = LeakAction.WARN,
    logger: Optional[logging.Logger] = _logger,
    *,
    threshold: float = 0.2,
    check_interval: float = 0.05,
    caller_context: CallerContext | None = None,
):
    """
    Context manager/decorator that detects event loop blocking within its scope.

    Args:
        action: Action to take when blocking is detected
        logger: Optional logger instance
        threshold: Minimum blocking duration to report (seconds)
        check_interval: How often to check for blocks (seconds)
        caller_context: Optional caller context (captured automatically at entry time)

    Example:
        # Basic usage
        async def main():
            with no_event_loop_blocking(threshold=0.05):
                time.sleep(0.1)  # This will be detected with stack trace

        # Handle blocking with detailed stack information
        try:
            with no_event_loop_blocking(action="raise"):
                requests.get("https://httpbin.org/delay/1")  # Synchronous HTTP call
        except EventLoopBlockError as e:
            print(f"Event loop blocked for {e.duration:.3f}s")
            print("Blocking code:")
            print(e.block_info.format_blocking_stack())

        # As decorator
        @no_event_loop_blocking(action="raise")
        async def my_async_function():
            requests.get("https://example.com")  # Synchronous HTTP call
    """
    return _EventLoopBlockContextManager(
        action=action,
        logger=logger,
        threshold=threshold,
        check_interval=check_interval,
        caller_context=caller_context,
    )
