import asyncio
import gc
import os
import sysconfig
import time

import pytest
from helpers import blockers
from pyleak import EventLoopBlockError, no_event_loop_blocking
from pyleak._loop_monitor import is_stdlib


def test_site_packages_inside_stdlib_dir_is_not_stdlib():
    stdlib = sysconfig.get_paths()["stdlib"]
    assert is_stdlib(os.path.join(stdlib, "threading.py"))
    assert not is_stdlib(os.path.join(stdlib, "site-packages", "app", "handlers.py"))
    assert not is_stdlib(os.path.join(stdlib, "dist-packages", "app", "handlers.py"))


def test_time_while_loop_is_not_running_is_not_a_block():
    loop = asyncio.new_event_loop()
    try:
        cm = no_event_loop_blocking(action="raise")
        loop.run_until_complete(cm.__aenter__())
        time.sleep(0.5)  # the loop is stopped, so nothing is being blocked
        loop.run_until_complete(cm.__aexit__(None, None, None))
    finally:
        loop.close()


def test_block_while_loop_runs_is_still_reported_after_pause():
    loop = asyncio.new_event_loop()
    try:
        cm = no_event_loop_blocking(action="raise")
        loop.run_until_complete(cm.__aenter__())
        time.sleep(0.3)

        async def block():
            await asyncio.sleep(0.05)
            time.sleep(0.5)
            await asyncio.sleep(0.05)

        loop.run_until_complete(block())
        try:
            loop.run_until_complete(cm.__aexit__(None, None, None))
        except EventLoopBlockError:
            return
        raise AssertionError("block after a paused period was not reported")
    finally:
        loop.close()


def test_block_right_after_loop_resumes_is_reported():
    loop = asyncio.new_event_loop()
    try:
        cm = no_event_loop_blocking(action="raise")
        loop.run_until_complete(cm.__aenter__())
        time.sleep(0.5)  # loop stopped: not a block

        async def blocks_before_first_await():
            time.sleep(0.5)

        loop.run_until_complete(blocks_before_first_await())
        try:
            loop.run_until_complete(cm.__aexit__(None, None, None))
        except EventLoopBlockError as e:
            assert e.block_count == 1
            assert e.blocking_events[0].duration < 0.8, "paused time was counted"
            return
        raise AssertionError("block right after the loop resumed was not reported")
    finally:
        loop.close()


def test_gil_block_right_after_loop_resumes_is_reported():
    loop = asyncio.new_event_loop()
    try:
        cm = no_event_loop_blocking(action="raise")
        loop.run_until_complete(cm.__aenter__())
        time.sleep(0.3)  # loop stopped: not a block

        async def holds_gil_before_first_await():
            blockers.gil_holding_blocker()
            await asyncio.sleep(0.3)

        loop.run_until_complete(holds_gil_before_first_await())
        try:
            loop.run_until_complete(cm.__aexit__(None, None, None))
        except EventLoopBlockError as e:
            assert e.block_count == 1
            return
        raise AssertionError("GIL block right after the loop resumed was not reported")
    finally:
        loop.close()


def _gc_pause_and_threshold():
    """A heap whose full collection clearly exceeds the returned threshold."""
    heap = [[i] for i in range(2_000_000)]
    start = time.perf_counter()
    gc.collect()
    pause = time.perf_counter() - start
    return heap, max(pause / 3, 0.005)


@pytest.mark.asyncio
async def test_garbage_collection_pause_is_not_a_block():
    heap, threshold = _gc_pause_and_threshold()
    async with no_event_loop_blocking(action="raise", threshold=threshold):
        await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0.05)
    del heap


@pytest.mark.asyncio
async def test_garbage_collection_in_another_thread_is_not_a_block():
    heap, threshold = _gc_pause_and_threshold()
    async with no_event_loop_blocking(action="raise", threshold=threshold):
        await asyncio.sleep(0.05)
        for _ in range(5):
            await asyncio.get_running_loop().run_in_executor(None, gc.collect)
            await asyncio.sleep(0.02)
    del heap


@pytest.mark.asyncio
async def test_block_around_garbage_collection_is_reported():
    heap, threshold = _gc_pause_and_threshold()
    with pytest.raises(EventLoopBlockError) as exc_info:
        async with no_event_loop_blocking(action="raise", threshold=threshold):
            await asyncio.sleep(0.05)
            time.sleep(threshold * 3)
            gc.collect()
            await asyncio.sleep(0.05)
    del heap
    duration = exc_info.value.blocking_events[0].duration
    # the collection (about 3 thresholds) is not counted
    assert threshold * 2.5 <= duration < threshold * 5
