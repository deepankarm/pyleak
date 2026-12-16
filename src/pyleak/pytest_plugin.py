"""
PyLeak pytest plugin for detecting leaked tasks, threads, and event loop blocking.

This plugin automatically wraps tests with pyleak detectors based on pytest markers.
"""

from __future__ import annotations

import inspect

import pytest

from pyleak.combined import CombinedLeakDetector, PyLeakConfig
from pyleak.utils import CallerContext


def should_monitor_test(item: pytest.Function) -> PyLeakConfig | None:
    """Check if test should be monitored and return config"""
    marker = item.get_closest_marker("no_leaks")
    if not marker:
        return None

    marker_args = {}
    if marker.args:
        # Naming detectors positionally selects only those detectors.
        marker_args = {"tasks": False, "threads": False, "blocking": False}
        for arg in marker.args:
            if arg == "tasks":
                marker_args["tasks"] = True
            elif arg == "threads":
                marker_args["threads"] = True
            elif arg == "blocking":
                marker_args["blocking"] = True
            elif arg == "all":
                marker_args.update({"tasks": True, "threads": True, "blocking": True})

    if marker.kwargs:
        marker_args.update(marker.kwargs)

    if not marker_args:
        marker_args = {"tasks": True, "threads": True, "blocking": True}

    return PyLeakConfig.from_marker_args(marker_args)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Function):
    """Wrap test execution with leak detection.

    tryfirst=True ensures pyleak wraps item.obj before other async runner
    plugins (e.g. pytest-trio, pytest-asyncio) consume it, so the leak
    detector runs inside the correct event loop.
    """

    config = should_monitor_test(item)
    if not config:
        yield
        return

    is_async = inspect.iscoroutinefunction(item.function)
    original_func = item.function
    if getattr(item, "instance", None) is not None:
        # Re-bind methods and classmethods; staticmethods have no __func__.
        bound = getattr(item.instance, item.originalname, None)
        if getattr(bound, "__func__", None) is item.function:
            original_func = bound
    caller_context = CallerContext(
        filename=item.fspath.strpath, name=item.name, lineno=None
    )

    if is_async:

        async def async_wrapper(*args, **kwargs):
            detector = CombinedLeakDetector(
                config=config, is_async=True, caller_context=caller_context
            )
            async with detector:
                return await original_func(*args, **kwargs)

        item.obj = async_wrapper
    else:

        def sync_wrapper(*args, **kwargs):
            detector = CombinedLeakDetector(
                config=config, is_async=False, caller_context=caller_context
            )
            with detector:
                return original_func(*args, **kwargs)

        item.obj = sync_wrapper

    try:
        yield
    finally:
        item.obj = original_func
