"""
Event Loop Block Detector with Stack Trace Support

Detect when the asyncio event loop is blocked by synchronous operations
and capture stack traces showing exactly what's blocking.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
import os
import threading
import time
import traceback
from dataclasses import dataclass
from typing import Any, Optional

from pyleak.base import (
    LeakAction,
    LeakError,
    _BaseLeakContextManager,
    _BaseLeakDetector,
)
from pyleak._loop_monitor import (
    LoopMonitor,
    Stall,
    active_scopes,
    gc_pauses,
    is_pyleak,
    is_stdlib,
    new_scope_token,
)
from pyleak.utils import CallerContext, find_my_caller, setup_logger

_logger = setup_logger(__name__)
_this_file_path = os.path.abspath(__file__)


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
        self.token = new_scope_token()
        # The heartbeat period bounds how precisely a stall is measured, so it
        # stays a small fraction of the threshold even when check_interval is coarse.
        self.tick = max(min(check_interval, threshold / 10), 0.001)
        self._since = 0.0
        self._monitor: Optional[LoopMonitor] = None
        self._last_monitor: Optional[LoopMonitor] = None
        self.block_count = 0
        self.total_blocked_time = 0.0
        self.monitor_thread: Optional[threading.Thread] = None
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
                if is_pyleak(stack[idx].filename)
            ),
            None,
        )
        if last_pyleak is None:
            return False
        return all(is_stdlib(frame.filename) for frame in stack[last_pyleak + 1 :])

    def start_monitoring(self):
        """Start monitoring the event loop for blocks. Must run on the loop thread."""
        self.monitoring = True
        self._since = time.perf_counter()
        self._monitor = LoopMonitor.acquire(self)
        self.monitor_thread = self._monitor.thread

    @property
    def _monitor_for_attribution(self) -> Optional[LoopMonitor]:
        return self._monitor or self._last_monitor

    def stop_monitoring(self):
        """Stop monitoring the event loop. Must run on the loop thread."""
        monitor, self._monitor = self._monitor, None
        if monitor is None:
            return
        self._last_monitor = monitor
        # Close the interval that is still open, so a block running right up
        # to the end of the scope is reported.
        due, stall = monitor.snapshot()
        self.on_interval(time.perf_counter(), due, stall)
        self.monitoring = False
        monitor.remove(self)

    def on_interval(self, now: float, due: float, stall: Stall) -> None:
        """Called on the loop thread when a heartbeat interval closes."""
        # Only the part of the stall after this scope was entered, and after the
        # loop was last seen stopped, counts.
        started = max(due, self._since, stall.paused_seen_at or due)
        lag = now - started - gc_pauses.time_within(started, now)
        if lag <= self.threshold:
            return
        try:
            self._report_stall(lag, started, stall)
        except Exception as e:
            self.logger.error(f"Event loop monitoring error: {e}", exc_info=True)

    def _report_stall(self, duration: float, started: float, stall: Stall) -> None:
        stack, owners = stall.pick()
        unowned = False
        if owners is not None and self.token not in owners:
            monitor = self._monitor_for_attribution
            if monitor is not None and any(
                monitor.owns(token, stall.picked_since or started) for token in owners
            ):
                return  # started by another scope active on this loop
            unowned = True
        if stack is not None:
            if unowned and not self._matches_caller(stack):
                return
            if self._is_pyleak_own_block(stack):
                return
        self._add_block(duration, stack)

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
        self._context_token = active_scopes.set(
            active_scopes.get() | {self.detector.token}
        )
        self.detector.start_monitoring()
        return self

    async def __aexit__(self, *args, **kwargs):
        self.detector.stop_monitoring()
        try:
            active_scopes.reset(self._context_token)
        except ValueError:  # exited from a different context than entered
            active_scopes.set(active_scopes.get() - {self.detector.token})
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
