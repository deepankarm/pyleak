"""Known cases where no_event_loop_blocking misses or misreports a block.

Each xfail is strict: once a fix makes the case pass, remove its marker.
"""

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


class TestCallerFilterControl:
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


@pytest.mark.xfail(
    strict=True,
    reason="pyleak's decorator wrapper frame sits between the caller and the blocking code",
)
async def test_decorated_function_in_other_module():
    with pytest.raises(EventLoopBlockError):
        await blockers.decorated_blocker()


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


NEW_TASK_REASON = "block runs in a separate task whose stack has no caller-file frame"
NEW_TASK_XFAIL = pytest.mark.xfail(strict=True, reason=NEW_TASK_REASON)


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(_create_task, id="create_task", marks=NEW_TASK_XFAIL),
        pytest.param(_call_soon, id="call_soon", marks=NEW_TASK_XFAIL),
        pytest.param(_gather, id="gather", marks=NEW_TASK_XFAIL),
        pytest.param(_shield, id="shield", marks=NEW_TASK_XFAIL),
        pytest.param(_anyio_task_group, id="anyio_task_group", marks=NEW_TASK_XFAIL),
        pytest.param(
            _asyncio_task_group,
            id="asyncio_task_group",
            marks=[
                pytest.mark.skipif(
                    sys.version_info < (3, 11), reason="TaskGroup needs 3.11"
                ),
                NEW_TASK_XFAIL,
            ],
        ),
        pytest.param(
            _wait_for,
            id="wait_for",
            marks=pytest.mark.xfail(
                sys.version_info < (3, 12),
                strict=True,
                reason="wait_for wraps the coroutine in a task before 3.12",
            ),
        ),
    ],
)
async def test_block_in_other_task_with_caller_filter(scenario):
    assert await blocks_reported(scoped_to_this_file(), scenario)


@pytest.mark.xfail(strict=True, reason=NEW_TASK_REASON)
@pytest.mark.parametrize(
    "with_middleware,path",
    [(True, "/block"), (False, "/stream"), (True, "/stream")],
    ids=["middleware-endpoint", "streaming", "middleware-streaming"],
)
async def test_fastapi_block_with_caller_filter(with_middleware, path):
    app = make_app(with_middleware=with_middleware)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:

        async def body():
            await c.get(path)
            await asyncio.sleep(0.3)

        assert await blocks_reported(scoped_to_this_file(), body)


GIL_REASON = (
    "the monitor thread cannot run while the GIL is held, and its next probe "
    "after the GIL is released returns instantly"
)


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


@pytest.mark.xfail(strict=True, reason=GIL_REASON)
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


@pytest.mark.xfail(
    strict=True,
    reason="one context manager instance is shared by all calls; self.detector is overwritten",
)
async def test_concurrent_calls_to_decorated_function():
    before = set(threading.enumerate())
    results = await asyncio.gather(
        blockers.shared_decorated(True),
        blockers.shared_decorated(False),
        return_exceptions=True,
    )
    await asyncio.sleep(0.3)
    leftover = [t for t in threading.enumerate() if t not in before and t.is_alive()]
    for thread in leftover:
        # stop orphaned monitors so they don't outlive this test's loop
        thread._target.__self__.monitoring = False

    assert isinstance(results[0], EventLoopBlockError)
    assert results[1] is None, "the call that never blocked raised"
    assert not leftover, f"{len(leftover)} monitor thread(s) still running"


@pytest.mark.xfail(
    strict=True,
    reason="blocks only slightly above threshold land in the monitor's sleep window",
)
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


@pytest.mark.xfail(
    strict=True,
    reason="consecutive blocks with identical stacks are merged into one",
)
async def test_separate_blocks_on_same_line_are_counted():
    async def body():
        for _ in range(3):
            time.sleep(0.3)
            await asyncio.sleep(0.1)

    blocks = await blocks_reported(no_event_loop_blocking(action="raise"), body)
    assert len(blocks) == 3


class TestMarker:
    @pytest.mark.xfail(
        strict=True,
        raises=TypeError,
        reason="plugin wraps the unbound item.function, dropping self",
    )
    @pytest.mark.no_leaks("blocking", blocking_threshold=5)
    async def test_marker_on_async_method(self):
        await asyncio.sleep(0)


@pytest.mark.xfail(
    strict=True,
    reason="positional marker args only enable detectors; the rest default to on",
)
@pytest.mark.no_leaks("blocking")
async def test_marker_blocking_only_ignores_task_leaks():
    asyncio.create_task(asyncio.sleep(10))


@pytest.mark.xfail(
    strict=True,
    reason="stop_monitoring joins the monitor on the loop thread while its probe "
    "waits for that same loop, stalling it for up to `threshold`",
)
async def test_exit_does_not_stall_the_loop():
    worst = 0.0
    for _ in range(20):
        cm = no_event_loop_blocking(action="raise", threshold=0.2, check_interval=0.01)
        async with cm:
            await asyncio.sleep(0.05)
            start = time.perf_counter()
        worst = max(worst, time.perf_counter() - start)
    assert worst < 0.05, f"__aexit__ held the loop for {worst:.3f}s"
