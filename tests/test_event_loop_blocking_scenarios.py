"""Blocking scenarios that stack-sampling alone used to miss or misreport."""

import asyncio
import sys
import threading
import time

import anyio
import httpx
import pytest

from helpers import blockers
from helpers.blocking_app import make_app
from pyleak import EventLoopBlockError, no_event_loop_blocking
from pyleak.utils import CallerContext

pytestmark = pytest.mark.asyncio

LOOP_INTERNALS = {"select", "_run_once", "run_forever", "run_until_complete"}


def scoped_to_this_file(**kwargs):
    """Pin the caller filter to this file.

    Auto-detected caller files usually include the launcher (`bin/pytest`,
    `<frozen runpy>`), which makes the filter match every stack. Pinning it
    reproduces the filtered behaviour regardless of how pytest was started.
    """
    return no_event_loop_blocking(
        action="raise",
        caller_context=CallerContext(filename=__file__, name="test", files={__file__}),
        **kwargs,
    )


async def blocks_reported(cm, body) -> list:
    try:
        async with cm:
            await body()
    except EventLoopBlockError as e:
        return e.blocking_events
    return []


class TestCallerFilter:
    async def test_direct_block_is_detected(self):
        async def body():
            time.sleep(0.5)

        assert await blocks_reported(scoped_to_this_file(), body)

    async def test_plain_await_into_other_module_is_detected(self):
        async def body():
            await blockers.async_blocker()
            await asyncio.sleep(0.3)

        assert await blocks_reported(scoped_to_this_file(), body)

    async def test_fastapi_plain_endpoint_is_detected(self):
        app = make_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:

            async def body():
                await c.get("/block")
                await asyncio.sleep(0.3)

            assert await blocks_reported(scoped_to_this_file(), body)

    async def test_unowned_block_outside_caller_files_is_not_reported(self):
        # Started before the context, so the context does not own it; its code
        # is outside the caller files, so the stack filter rejects it.
        task = asyncio.create_task(blockers.delayed_blocker(0.1))

        async def body():
            await asyncio.sleep(0.9)

        assert not await blocks_reported(scoped_to_this_file(), body)
        await task

    async def test_unowned_block_in_caller_file_is_reported(self):
        async def delayed_blocker_here():
            await asyncio.sleep(0.1)
            time.sleep(0.5)

        task = asyncio.create_task(delayed_blocker_here())

        async def body():
            await asyncio.sleep(0.9)

        assert await blocks_reported(scoped_to_this_file(), body)
        await task


async def test_decorated_function_in_other_module():
    with pytest.raises(EventLoopBlockError):
        await blockers.decorated_blocker()


async def test_decorator_accepts_caller_files_as_list():
    @no_event_loop_blocking(
        action="raise",
        caller_context=CallerContext(filename=__file__, name="t", files=[__file__]),
    )
    async def blocker():
        time.sleep(0.5)

    with pytest.raises(EventLoopBlockError):
        await blocker()


async def _create_task():
    task = asyncio.create_task(blockers.async_blocker())
    await asyncio.sleep(0.8)
    await task


async def _call_soon():
    asyncio.get_running_loop().call_soon(blockers.sync_blocker)
    await asyncio.sleep(0.8)


async def _gather():
    await asyncio.gather(blockers.async_blocker(), asyncio.sleep(0.8))


async def _wait_for():
    await asyncio.wait_for(blockers.async_blocker(), 5)
    await asyncio.sleep(0.3)


async def _shield():
    await asyncio.shield(blockers.async_blocker())
    await asyncio.sleep(0.3)


async def _anyio_task_group():
    async with anyio.create_task_group() as tg:
        tg.start_soon(blockers.async_blocker)
    await asyncio.sleep(0.3)


async def _asyncio_task_group():
    async with asyncio.TaskGroup() as tg:
        tg.create_task(blockers.async_blocker())
    await asyncio.sleep(0.3)


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(_create_task, id="create_task"),
        pytest.param(_call_soon, id="call_soon"),
        pytest.param(_gather, id="gather"),
        pytest.param(_wait_for, id="wait_for"),
        pytest.param(_shield, id="shield"),
        pytest.param(_anyio_task_group, id="anyio_task_group"),
        pytest.param(
            _asyncio_task_group,
            id="asyncio_task_group",
            marks=pytest.mark.skipif(
                sys.version_info < (3, 11), reason="TaskGroup needs 3.11"
            ),
        ),
    ],
)
async def test_block_in_task_started_by_context(scenario):
    assert await blocks_reported(scoped_to_this_file(), scenario)


@pytest.mark.parametrize(
    "with_middleware,path",
    [(True, "/block"), (False, "/stream"), (True, "/stream")],
    ids=["middleware-endpoint", "streaming", "middleware-streaming"],
)
async def test_fastapi_block_in_task_started_by_context(with_middleware, path):
    app = make_app(with_middleware=with_middleware)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:

        async def body():
            await c.get(path)
            await asyncio.sleep(0.3)

        assert await blocks_reported(scoped_to_this_file(), body)


async def _gil_on_loop_mid():
    await asyncio.sleep(0.07)
    blockers.gil_holding_blocker()
    await asyncio.sleep(0.4)


async def _gil_on_loop_end():
    await asyncio.sleep(0.07)
    blockers.gil_holding_blocker()


async def _gil_in_worker_thread():
    await asyncio.sleep(0.07)
    await asyncio.to_thread(blockers.gil_holding_blocker)
    await asyncio.sleep(0.4)


@pytest.mark.parametrize(
    "body",
    [_gil_on_loop_mid, _gil_on_loop_end, _gil_in_worker_thread],
    ids=["loop-thread-mid", "loop-thread-end", "to_thread"],
)
async def test_gil_holding_call_is_detected(body):
    blocks = await blocks_reported(no_event_loop_blocking(action="raise"), body)
    assert blocks, "loop was frozen but no block was reported"
    for block in blocks:
        if block.blocking_stack:
            innermost = block.blocking_stack[-1].name
            assert innermost not in LOOP_INTERNALS, f"block blamed on {innermost}"


async def test_concurrent_calls_to_decorated_function():
    before = set(threading.enumerate())
    results = await asyncio.gather(
        blockers.shared_decorated(True),
        blockers.shared_decorated(False),
        return_exceptions=True,
    )
    await asyncio.sleep(0.3)
    leftover = [t for t in threading.enumerate() if t not in before and t.is_alive()]

    assert isinstance(results[0], EventLoopBlockError)
    assert not leftover, f"{len(leftover)} monitor thread(s) still running"


async def test_concurrent_context_does_not_report_other_tasks_block():
    results = await asyncio.gather(
        blockers.shared_decorated(True),
        blockers.shared_decorated(False),
        return_exceptions=True,
    )
    assert isinstance(results[0], EventLoopBlockError)
    assert results[1] is None, "the call that never blocked raised"


async def test_nested_contexts_both_report():
    with pytest.raises(EventLoopBlockError):
        async with no_event_loop_blocking(action="raise"):
            blocks = await blocks_reported(
                no_event_loop_blocking(action="raise"), blockers.async_blocker
            )
            assert blocks


async def test_block_just_above_threshold():
    missed = 0
    for i in range(15):

        async def body(i=i):
            await asyncio.sleep(0.013 * i)
            time.sleep(0.24)
            await asyncio.sleep(0.3)

        if not await blocks_reported(no_event_loop_blocking(action="raise"), body):
            missed += 1
    assert missed == 0, f"missed {missed}/15 blocks of 0.24s with threshold 0.2s"


async def test_separate_blocks_on_same_line_are_counted():
    async def body():
        for _ in range(3):
            time.sleep(0.3)
            await asyncio.sleep(0.1)

    blocks = await blocks_reported(no_event_loop_blocking(action="raise"), body)
    assert len(blocks) == 3


async def test_block_duration_is_measured():
    async def body():
        time.sleep(0.5)

    blocks = await blocks_reported(no_event_loop_blocking(action="raise"), body)
    assert len(blocks) == 1
    assert 0.45 <= blocks[0].duration <= 0.6


async def test_exit_does_not_stall_the_loop():
    worst = 0.0
    for _ in range(20):
        cm = no_event_loop_blocking(action="raise", threshold=0.2, check_interval=0.01)
        async with cm:
            await asyncio.sleep(0.05)
            start = time.perf_counter()
        worst = max(worst, time.perf_counter() - start)
    assert worst < 0.05, f"__aexit__ held the loop for {worst:.3f}s"


@pytest.mark.no_leaks("blocking")
async def test_marker_blocking_only_ignores_task_leaks():
    asyncio.create_task(asyncio.sleep(10))
